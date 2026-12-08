"""Integration tests for SQLite + key backups, restore, rehearsal, and auto-upgrade guard."""

from __future__ import annotations

import hashlib
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from alembic import command

from polyweb.persistence.database_backup import (
    BACKUP_DB_FILENAME,
    BACKUP_KEY_FILENAME,
    backup_database_with_key,
    rehearse_database_upgrade,
    restore_database_with_key,
    verify_backup_checkpoint,
)
from polyweb.persistence.database_cli import _run
from polyweb.persistence.database_migrations import (
    DatabaseMigrationError,
    DatabaseUpgradeRequired,
    _config,
    database_status,
    migration_head,
    upgrade_database,
)
from polyweb.persistence.storage import SQLiteRepository


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _seed_at_revision(db_path: Path, revision: str) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    command.upgrade(_config(db_path), revision)
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute(
            "INSERT INTO runtime_settings (key, value_json) VALUES (?, ?)",
            ("upgrade_sentinel", '"keep-me-intact"'),
        )
        conn.commit()
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.commit()


def test_backup_verify_and_restore_preserves_wal_data_and_key_and_purges_side_files(
    tmp_path: Path,
) -> None:
    live_dir = tmp_path / "live"
    backup_dir = tmp_path / "external-backup"
    db_path = live_dir / "polyweb.db"
    key_path = live_dir / ".secret_key"
    live_dir.mkdir(parents=True)
    key_path.write_bytes(b"super-secret-master-key-bytes-32!")

    _seed_at_revision(db_path, "0001_alpha_baseline")

    # Backup strictly outside live_dir
    with pytest.raises(DatabaseMigrationError, match="outside the live database directory"):
        backup_database_with_key(db_path, live_dir, encryption_key_file=key_path)

    checkpoint = backup_database_with_key(db_path, backup_dir, encryption_key_file=key_path)
    assert checkpoint.alembic_revision == "0001_alpha_baseline"
    assert checkpoint.key_sha256 == _sha256(key_path)
    verified = verify_backup_checkpoint(backup_dir)
    assert verified == checkpoint

    # Mutate live DB (upgrade + overwrite sentinel + leave active WAL side files) and key
    upgrade_database(db_path, auto_upgrade=True)
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "UPDATE runtime_settings SET value_json = '\"mutated\"' WHERE key = 'upgrade_sentinel'"
        )
        conn.commit()
    key_path.write_bytes(b"corrupted-key")
    # Create a fake leftover WAL file to prove restore removes stale side files cleanly
    db_path.with_name(f"{db_path.name}-wal").write_bytes(b"stale-wal-garbage")

    restored = restore_database_with_key(backup_dir, db_path, encryption_key_file=key_path)
    assert restored.alembic_revision == "0001_alpha_baseline"
    assert key_path.read_bytes() == b"super-secret-master-key-bytes-32!"
    with closing(sqlite3.connect(db_path)) as conn:
        row = conn.execute(
            "SELECT value_json FROM runtime_settings WHERE key = 'upgrade_sentinel'"
        ).fetchone()
        assert row == ('"keep-me-intact"',)


def test_verify_backup_detects_tampered_database_or_key(tmp_path: Path) -> None:
    live_dir = tmp_path / "live"
    backup_dir = tmp_path / "backup"
    db_path = live_dir / "polyweb.db"
    key_path = live_dir / ".secret_key"
    live_dir.mkdir(parents=True)
    key_path.write_bytes(b"original-key-material")
    _seed_at_revision(db_path, "0001_alpha_baseline")

    backup_database_with_key(db_path, backup_dir, encryption_key_file=key_path)

    # Tamper with backup key
    (backup_dir / BACKUP_KEY_FILENAME).write_bytes(b"tampered-key-material")
    with pytest.raises(DatabaseMigrationError, match="key SHA-256 mismatch"):
        verify_backup_checkpoint(backup_dir)

    # Restore key, tamper with backup DB
    (backup_dir / BACKUP_KEY_FILENAME).write_bytes(b"original-key-material")
    (backup_dir / BACKUP_DB_FILENAME).write_bytes(b"not-a-sqlite-db")
    with pytest.raises(DatabaseMigrationError, match="database SHA-256 mismatch"):
        verify_backup_checkpoint(backup_dir)


def test_rehearse_upgrades_isolated_copy_without_mutating_live_db(tmp_path: Path) -> None:
    db_path = tmp_path / "live" / "polyweb.db"
    _seed_at_revision(db_path, "0001_alpha_baseline")
    before_hash = _sha256(db_path)

    result = rehearse_database_upgrade(db_path, tmp_path / "rehearsal")
    assert result.previous_revision == "0001_alpha_baseline"
    assert result.current_revision == migration_head()
    assert result.changed is True

    # Live DB must remain untouched at 0001_alpha_baseline
    assert database_status(db_path).current_revision == "0001_alpha_baseline"
    assert _sha256(db_path) == before_hash


async def test_auto_upgrade_false_refuses_startup_without_mutating_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "live" / "polyweb.db"
    _seed_at_revision(db_path, "0001_alpha_baseline")
    before_hash = _sha256(db_path)

    monkeypatch.setenv("POLYWEB_DB_AUTO_UPGRADE", "false")
    with pytest.raises(DatabaseUpgradeRequired, match="POLYWEB_DB_AUTO_UPGRADE=false"):
        await SQLiteRepository.open(db_path)

    assert database_status(db_path).current_revision == "0001_alpha_baseline"
    assert _sha256(db_path) == before_hash


def test_polyweb_db_cli_backup_verify_rehearse_and_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("POLYWEB_DB", raising=False)
    live_dir = tmp_path / "live"
    backup_dir = tmp_path / "cli-backup"
    db_path = live_dir / "polyweb.db"
    key_path = live_dir / ".secret_key"
    live_dir.mkdir(parents=True)
    key_path.write_bytes(b"cli-key-data")
    _seed_at_revision(db_path, "0001_alpha_baseline")

    assert _run(["--database", str(db_path), "rehearse"]) == 0
    assert database_status(db_path).current_revision == "0001_alpha_baseline"
    assert (
        _run(
            [
                "--database",
                str(db_path),
                "backup",
                "--out",
                str(backup_dir),
                "--key-file",
                str(key_path),
            ]
        )
        == 0
    )
    assert _run(["--database", str(db_path), "verify-backup", "--dir", str(backup_dir)]) == 0
    assert _run(["--database", str(db_path), "upgrade"]) == 0
    assert database_status(db_path).current_revision == migration_head()
    assert (
        _run(
            [
                "--database",
                str(db_path),
                "restore",
                "--dir",
                str(backup_dir),
                "--key-file",
                str(key_path),
            ]
        )
        == 0
    )
    assert database_status(db_path).current_revision == "0001_alpha_baseline"
