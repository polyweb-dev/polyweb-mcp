"""Adversarial multi-step real-SQLite + vault-key upgrade & rollback tests."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from alembic import command
from cryptography.fernet import Fernet

from polyweb.models.release import (
    BackupCheckpoint,
    ChannelIndex,
    InstalledState,
    ReleaseDocsLinks,
    ReleaseImages,
    ReleaseManifest,
    ReleaseVerification,
    UpgradeMetadata,
    UpgradeStep,
)
from polyweb.persistence.database_backup import (
    CHECKPOINT_FILENAME,
    backup_database_with_key,
    restore_database_with_key,
    snapshot_database_for_rehearsal,
    verify_backup_checkpoint,
)
from polyweb.persistence.database_migrations import DatabaseMigrationError, _config, database_status
from polyweb.services.release_updater import ReleaseUpdater


def _img(kind: str, tag: str) -> str:
    fill = (tag.encode("utf-8").hex() * 16)[:64]
    return f"ghcr.io/polyweb-dev/polyweb-{kind}@sha256:{fill}"


class RealSqliteMultiStepBackend:
    """Drives real SQLite WAL files, real Fernet-encrypted rows, and custom step migrations."""

    def __init__(self, db_path: Path, key_path: Path, initial: InstalledState) -> None:
        self.db_path = db_path
        self.key_path = key_path
        self.live = initial
        self.fail_step2_after_partial_ddl: bool = False
        self.fail_step2_verify: bool = False
        self.rotate_key_on_step2: bool = False

    def inspect_installed(self) -> InstalledState:
        return self.live

    def check_disk_space(self, required_bytes: int) -> None:
        del required_bytes

    def pull_image(self, image_ref: str) -> None:
        del image_ref

    def rehearse_chain(self, steps: list[UpgradeStep]) -> None:
        import tempfile

        with tempfile.TemporaryDirectory(prefix="polyweb-adv-rehearse-") as tmp:
            copy_db = snapshot_database_for_rehearsal(self.db_path, Path(tmp))
            for step in steps:
                if not step.requires_migration:
                    continue
                self._apply_mock_migration(
                    copy_db, step.expected_alembic_revision, fail=False, is_rehearsal=True
                )

    def quiesce_writers(self) -> None:
        return None

    def create_backup(self, step_dir: Path) -> BackupCheckpoint:
        return backup_database_with_key(self.db_path, step_dir, encryption_key_file=self.key_path)

    def _apply_mock_migration(
        self, target_db: Path, rev: str, *, fail: bool, is_rehearsal: bool = False
    ) -> str:
        if rev == "0002_capacity_actor":
            command.upgrade(_config(target_db), "0002_capacity_actor")
            with closing(sqlite3.connect(target_db)) as conn:
                # Transform sentinel row during Step 1 so r1 is distinguishable from r0!
                conn.execute(
                    "UPDATE runtime_settings SET value_json = '\"step1-transformed\"' "
                    "WHERE key = 'sentinel'"
                )
                conn.commit()
            return "0002_capacity_actor"
        if rev == "0003_vault_rbac":
            # Step 2 writes partial data/DDL and optionally rotates key before failing
            with closing(sqlite3.connect(target_db)) as conn:
                conn.execute(
                    "UPDATE runtime_settings SET value_json = '\"step2-mutated\"' "
                    "WHERE key = 'sentinel'"
                )
                conn.commit()
            if self.rotate_key_on_step2 and not is_rehearsal:
                self.key_path.write_bytes(Fernet.generate_key())
            if fail:
                raise RuntimeError("simulated step-2 migration crash after partial write")
            command.upgrade(_config(target_db), "0003_vault_rbac")
            return "0003_vault_rbac"
        return rev

    def run_migration(self, job_id: str, step_index: int, step: UpgradeStep) -> str:
        del job_id, step_index
        return self._apply_mock_migration(
            self.db_path,
            step.expected_alembic_revision,
            fail=(step.to_version == "0.2.0" and self.fail_step2_after_partial_ddl),
        )

    def start_stack(self, backend_image: str, ui_image: str) -> None:
        self.live = self.live.model_copy(
            update={"backend_digest": backend_image, "ui_digest": ui_image}
        )

    def verify_stack(self, step: UpgradeStep) -> None:
        if step.to_version == "0.2.0" and self.fail_step2_verify:
            raise RuntimeError("step-2 UI/MCP verification failed")
        actual = database_status(self.db_path).current_revision
        assert actual == step.expected_alembic_revision
        self.live = self.live.model_copy(
            update={"version": step.to_version, "alembic_revision": actual or ""}
        )

    def verify_rollback_stack(self, backend_image: str, ui_image: str, schema: str) -> None:
        actual = database_status(self.db_path).current_revision
        assert actual == schema
        assert self.live.backend_digest == backend_image
        assert self.live.ui_digest == ui_image

    def restore_backup(
        self,
        backup_dir: Path,
        *,
        expected_db_sha256: str,
        expected_key_sha256: str | None,
        expected_revision: str,
    ) -> BackupCheckpoint:
        return restore_database_with_key(
            backup_dir,
            self.db_path,
            encryption_key_file=self.key_path,
            expected_db_sha256=expected_db_sha256,
            expected_key_sha256=expected_key_sha256,
            expected_revision=expected_revision,
        )


def _seed_encrypted_db(db_path: Path, key_path: Path) -> bytes:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    key_bytes = Fernet.generate_key()
    key_path.write_bytes(key_bytes)
    fernet = Fernet(key_bytes)
    ciphertext = fernet.encrypt(b"provider-secret-value-123").decode("ascii")

    command.upgrade(_config(db_path), "0001_alpha_baseline")
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA wal_autocheckpoint = 0")
        conn.execute(
            "INSERT INTO runtime_settings (key, value_json) VALUES ('sentinel', '\"step0\"')"
        )
        conn.execute(
            "INSERT INTO runtime_settings (key, value_json) VALUES ('vault_blob', ?)",
            (f'"{ciphertext}"',),
        )
        conn.commit()
    return key_bytes


def _real_catalog() -> tuple[InstalledState, ChannelIndex]:
    def _m(v: str, schema: str, min_s: str, prev: str | None = None) -> ReleaseManifest:
        return ReleaseManifest(
            version=v,
            channel="beta",
            git_sha="a" * 40,
            built_at="2026-12-08T10:00:00Z",
            alembic_revision=schema,
            images=ReleaseImages(backend=_img("backend", v), ui=_img("ui", v)),
            upgrade=UpgradeMetadata(min_supported_source=min_s, required_previous_stop=prev),
            docs=ReleaseDocsLinks(
                guide_url="https://docs.polyweb.dev/beta/",
                release_notes_url=f"https://docs.polyweb.dev/releases/v{v.replace('.', '-')}/",
            ),
            verification=ReleaseVerification(smoke_passed_at="2026-12-08T10:01:00Z"),
        )

    r0 = _m("0.1.0", "0001_alpha_baseline", "0.1.0")
    r1 = _m("0.1.1", "0002_capacity_actor", "0.1.0")
    r2 = _m("0.2.0", "0003_vault_rbac", "0.1.1", prev="0.1.1")
    installed = InstalledState(
        version="0.1.0",
        channel="beta",
        backend_digest=r0.images.backend,
        ui_digest=r0.images.ui,
        alembic_revision="0001_alpha_baseline",
    )
    catalog = ChannelIndex(
        generated_at="2026-12-08T10:05:00Z",
        channels={"stable": None, "beta": "0.2.0", "nightly": None},
        releases={"0.1.0": r0, "0.1.1": r1, "0.2.0": r2},
    )
    return installed, catalog


def test_step2_partial_migration_and_key_rotation_rolls_back_to_step1_with_decryptable_vault(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "live" / "polyweb.db"
    key_path = tmp_path / "live" / ".secret_key"
    orig_key = _seed_encrypted_db(db_path, key_path)
    installed, catalog = _real_catalog()

    backend = RealSqliteMultiStepBackend(db_path, key_path, installed)
    backend.fail_step2_after_partial_ddl = True
    backend.rotate_key_on_step2 = True

    updater = ReleaseUpdater(backend, tmp_path / "state", backups_root=tmp_path / "backups")
    plan = updater.plan_upgrade(catalog)
    job, _, _ = updater.create_job(plan, requested_by="admin-1")
    result = updater.execute_job(job.job_id)

    # Must roll back cleanly to verified Step 1 (0.1.1 / 0002_capacity_actor), NOT Step 0!
    assert result.status == "rolled_back"
    assert result.last_verified_version == "0.1.1"
    assert result.last_verified_schema == "0002_capacity_actor"
    assert database_status(db_path).current_revision == "0002_capacity_actor"

    # Key must be restored to orig_key and vault blob must decrypt cleanly!
    assert key_path.read_bytes() == orig_key
    with closing(sqlite3.connect(db_path)) as conn:
        sentinel = conn.execute(
            "SELECT value_json FROM runtime_settings WHERE key='sentinel'"
        ).fetchone()
        blob = conn.execute(
            "SELECT value_json FROM runtime_settings WHERE key='vault_blob'"
        ).fetchone()
    assert sentinel == ('"step1-transformed"',)
    assert blob is not None
    decrypted = Fernet(key_path.read_bytes()).decrypt(blob[0].strip('"').encode("ascii"))
    assert decrypted == b"provider-secret-value-123"


def test_checkpoint_reuse_swap_and_incomplete_key_metadata_are_rejected(tmp_path: Path) -> None:
    db_path = tmp_path / "live" / "polyweb.db"
    key_path = tmp_path / "live" / ".secret_key"
    _seed_encrypted_db(db_path, key_path)

    good_dir = tmp_path / "backups" / "cp1"
    cp1 = backup_database_with_key(db_path, good_dir, encryption_key_file=key_path)

    # Reusing an existing checkpoint directory must be refused (never clobber good checkpoint)
    with pytest.raises(DatabaseMigrationError, match="already exists"):
        backup_database_with_key(db_path, good_dir, encryption_key_file=key_path)

    # Restoring a keyed checkpoint without a destination key path must be refused
    with pytest.raises(DatabaseMigrationError, match="no encryption_key_file target"):
        restore_database_with_key(good_dir, db_path, encryption_key_file=None)

    # Swap checkpoint with a different valid same-revision backup -> journal hash binding rejects!
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "UPDATE runtime_settings SET value_json = '\"different-data\"' WHERE key='sentinel'"
        )
        conn.commit()
    other_dir = tmp_path / "backups" / "cp2"
    backup_database_with_key(db_path, other_dir, encryption_key_file=key_path)

    with pytest.raises(DatabaseMigrationError, match="does not match journal record"):
        verify_backup_checkpoint(
            other_dir,
            expected_db_sha256=cp1.database_sha256,
            expected_revision=cp1.alembic_revision,
        )

    # Nulling key_filename while keeping key_sha256 must fail checkpoint validation
    meta = json.loads((good_dir / CHECKPOINT_FILENAME).read_text(encoding="utf-8"))
    meta["key_filename"] = None
    bad_dir = tmp_path / "backups" / "null-key-name"
    bad_dir.mkdir(parents=True)
    (bad_dir / CHECKPOINT_FILENAME).write_text(json.dumps(meta), encoding="utf-8")
    with pytest.raises(DatabaseMigrationError, match="invalid checkpoint metadata"):
        verify_backup_checkpoint(bad_dir, expected_key_sha256=cp1.key_sha256)
