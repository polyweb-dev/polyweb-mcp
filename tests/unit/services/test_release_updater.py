"""Unit tests for the crash-safe host updater state machine, rollback, and reconciliation."""

from __future__ import annotations

from pathlib import Path

import pytest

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
from polyweb.services.release_updater import (
    ReleaseUpdater,
    UpdaterBusyError,
    UpdaterConflictError,
    UpdaterError,
)


def _img(kind: str, tag: str) -> str:
    fill = (tag.encode("utf-8").hex() * 16)[:64]
    return f"ghcr.io/polyweb-dev/polyweb-{kind}@sha256:{fill}"


def _manifest(
    version: str, schema: str, min_source: str, prev_stop: str | None = None
) -> ReleaseManifest:
    return ReleaseManifest(
        version=version,
        channel="beta",
        git_sha="abcdef1" + ("0" * 33),
        built_at="2026-12-08T10:00:00Z",
        alembic_revision=schema,
        images=ReleaseImages(backend=_img("backend", version), ui=_img("ui", version)),
        upgrade=UpgradeMetadata(
            min_supported_source=min_source,
            required_previous_stop=prev_stop,
            estimated_downtime_seconds=15,
        ),
        docs=ReleaseDocsLinks(
            guide_url="https://docs.polyweb.dev/beta/",
            release_notes_url=f"https://docs.polyweb.dev/releases/v{version.replace('.', '-')}/",
        ),
        verification=ReleaseVerification(smoke_passed_at="2026-12-08T10:05:00Z"),
    )


class FakeRuntimeBackend:
    """In-memory host runtime with controllable fault injection per step."""

    def __init__(self, initial: InstalledState) -> None:
        self.live = initial
        self.backups: dict[str, tuple[str, str, str]] = {}
        self.calls: list[str] = []
        self.fail_rehearsal_on: set[str] = set()
        self.fail_backup_on_step: set[str] = set()
        self.fail_migration_on: set[str] = set()
        self.fail_verify_on: set[str] = set()
        self.fail_rollback: bool = False

    def inspect_installed(self) -> InstalledState:
        return self.live

    def check_disk_space(self, required_bytes: int) -> None:
        self.calls.append(f"disk:{required_bytes}")

    def pull_image(self, image_ref: str) -> None:
        self.calls.append(f"pull:{image_ref}")

    def rehearse_chain(self, steps: list[UpgradeStep]) -> None:
        for step in steps:
            self.calls.append(f"rehearse:{step.to_version}")
            if step.to_version in self.fail_rehearsal_on:
                raise RuntimeError(f"rehearsal migration failed for {step.to_version}")

    def quiesce_writers(self) -> None:
        self.calls.append("quiesce")

    def create_backup(self, step_dir: Path) -> BackupCheckpoint:
        self.calls.append(f"backup:{self.live.version}:{self.live.alembic_revision}")
        if self.live.version in self.fail_backup_on_step:
            raise RuntimeError("disk full during backup")
        digest = (self.live.alembic_revision.encode().hex() * 8)[:64]
        self.backups[str(step_dir)] = (self.live.version, self.live.alembic_revision, digest)
        return BackupCheckpoint(
            created_at="2026-12-08T10:00:00Z",
            database_filename="polyweb.db",
            database_sha256=digest,
            alembic_revision=self.live.alembic_revision,
            key_filename=".secret_key",
            key_sha256="b" * 64,
        )

    def run_migration(self, job_id: str, step_index: int, step: UpgradeStep) -> str:
        self.calls.append(f"migrate:{job_id}:{step_index}:{step.to_version}")
        if step.to_version in self.fail_migration_on:
            raise RuntimeError(f"migration failed on {step.to_version}")
        self.live = self.live.model_copy(
            update={"alembic_revision": step.expected_alembic_revision}
        )
        return step.expected_alembic_revision

    def start_stack(self, backend_image: str, ui_image: str) -> None:
        self.calls.append(f"start:{backend_image}")
        self.live = self.live.model_copy(
            update={"backend_digest": backend_image, "ui_digest": ui_image}
        )

    def verify_stack(self, step: UpgradeStep) -> None:
        self.calls.append(f"verify:{step.to_version}")
        if step.to_version in self.fail_verify_on:
            raise RuntimeError(f"readiness check failed for {step.to_version}")
        if self.live.backend_digest != step.backend_image or self.live.ui_digest != step.ui_image:
            raise RuntimeError("image digest mismatch during verify")
        if self.live.alembic_revision != step.expected_alembic_revision:
            raise RuntimeError("schema mismatch during verify")
        self.live = self.live.model_copy(update={"version": step.to_version})

    def verify_rollback_stack(self, backend_image: str, ui_image: str, schema: str) -> None:
        self.calls.append(f"verify_rollback:{schema}")
        if self.fail_rollback:
            raise RuntimeError("rollback verification failed")
        assert self.live.backend_digest == backend_image
        assert self.live.ui_digest == ui_image
        assert self.live.alembic_revision == schema

    def restore_backup(
        self,
        backup_dir: Path,
        *,
        expected_db_sha256: str,
        expected_key_sha256: str | None,
        expected_revision: str,
    ) -> BackupCheckpoint:
        del expected_key_sha256
        self.calls.append(f"restore:{backup_dir}")
        version, schema, digest = self.backups[str(backup_dir)]
        assert digest == expected_db_sha256
        assert schema == expected_revision
        self.live = self.live.model_copy(update={"version": version, "alembic_revision": schema})
        return BackupCheckpoint(
            created_at="2026-12-08T10:00:00Z",
            database_filename="polyweb.db",
            database_sha256=digest,
            alembic_revision=schema,
        )


def _two_step_catalog() -> tuple[InstalledState, ChannelIndex]:
    r0 = _manifest("0.1.0", "0009_usage_event_cost", "0.1.0")
    r1 = _manifest("0.1.1", "0010_step_one", "0.1.0")
    r2 = _manifest("0.2.0", "0011_step_two", "0.1.1", prev_stop="0.1.1")
    installed = InstalledState(
        version="0.1.0",
        channel="beta",
        backend_digest=r0.images.backend,
        ui_digest=r0.images.ui,
        alembic_revision="0009_usage_event_cost",
    )
    catalog = ChannelIndex(
        generated_at="2026-12-08T12:00:00Z",
        channels={"stable": None, "beta": "0.2.0", "nightly": None},
        releases={"0.1.0": r0, "0.1.1": r1, "0.2.0": r2},
    )
    return installed, catalog


def test_two_step_upgrade_succeeds_and_is_idempotent_after_completion(tmp_path: Path) -> None:
    installed, catalog = _two_step_catalog()
    backend = FakeRuntimeBackend(installed)
    updater = ReleaseUpdater(backend, tmp_path / "state")

    plan = updater.plan_upgrade(catalog)
    job, token, should_exec = updater.create_job(
        plan, requested_by="admin-1", idempotency_key="req-1"
    )
    assert should_exec is True
    assert token is not None

    result = updater.execute_job(job.job_id)
    assert result.status == "completed"
    assert result.last_verified_version == "0.2.0"
    assert result.last_verified_schema == "0011_step_two"
    calls_after_complete = len(backend.calls)

    # Replaying the exact same idempotency_key must NOT rotate token or re-run!
    same_job, retry_token, retry_exec = updater.create_job(
        plan, requested_by="admin-1", idempotency_key="req-1"
    )
    assert same_job.job_id == job.job_id
    assert retry_token is None
    assert retry_exec is False
    assert updater.execute_job(job.job_id).status == "completed"
    assert len(backend.calls) == calls_after_complete

    # Reusing same idempotency_key with a different actor must be rejected
    with pytest.raises(UpdaterConflictError):
        updater.create_job(plan, requested_by="admin-2", idempotency_key="req-1")


def test_preflight_rehearsal_failure_causes_zero_downtime(tmp_path: Path) -> None:
    installed, catalog = _two_step_catalog()
    backend = FakeRuntimeBackend(installed)
    backend.fail_rehearsal_on.add("0.2.0")
    updater = ReleaseUpdater(backend, tmp_path / "state")

    plan = updater.plan_upgrade(catalog)
    job, _, _ = updater.create_job(plan, requested_by="admin-1")
    result = updater.execute_job(job.job_id)

    assert result.status == "failed"
    assert not any(call.startswith(("quiesce", "migrate:", "start:")) for call in backend.calls)


def test_backup_failure_restarts_verified_stack_instead_of_stranding_offline(
    tmp_path: Path,
) -> None:
    installed, catalog = _two_step_catalog()
    backend = FakeRuntimeBackend(installed)
    backend.fail_backup_on_step.add("0.1.0")
    updater = ReleaseUpdater(backend, tmp_path / "state")

    plan = updater.plan_upgrade(catalog)
    job, _, _ = updater.create_job(plan, requested_by="admin-1")
    result = updater.execute_job(job.job_id)

    assert result.status == "failed"
    assert any(call.startswith("start:") for call in backend.calls)
    assert not any(call.startswith("restore:") for call in backend.calls)


def test_crash_at_step_verified_preserves_step_one_milestone_never_restores_step_zero(
    tmp_path: Path,
) -> None:
    installed, catalog = _two_step_catalog()
    backend = FakeRuntimeBackend(installed)
    updater = ReleaseUpdater(backend, tmp_path / "state")
    plan = updater.plan_upgrade(catalog)
    job, _, _ = updater.create_job(plan, requested_by="admin-1")

    # Simulate Step 1 completed and saved as step_verified, then crash before Step 2 begins
    r1 = catalog.releases["0.1.1"]
    step1_cp = updater.store.save(
        job.model_copy(
            update={
                "status": "step_verified",
                "current_step_index": 0,
                "last_verified_version": "0.1.1",
                "last_verified_backend_image": r1.images.backend,
                "last_verified_ui_image": r1.images.ui,
                "last_verified_schema": "0010_step_one",
            }
        )
    )
    backend.live = InstalledState(
        version="0.1.1",
        channel="beta",
        backend_digest=r1.images.backend,
        ui_digest=r1.images.ui,
        alembic_revision="0010_step_one",
    )

    reconciled = updater.reconcile_on_startup()
    assert reconciled is not None
    assert reconciled.job_id == step1_cp.job_id
    assert reconciled.status == "failed"
    assert reconciled.last_verified_version == "0.1.1"
    assert reconciled.last_verified_schema == "0010_step_one"
    assert backend.live.alembic_revision == "0010_step_one"
    assert not any(call.startswith("restore:") for call in backend.calls)


def test_crash_during_rollback_after_exposure_marker_halts_and_forbids_second_restore(
    tmp_path: Path,
) -> None:
    installed, catalog = _two_step_catalog()
    backend = FakeRuntimeBackend(installed)
    updater = ReleaseUpdater(backend, tmp_path / "state")
    plan = updater.plan_upgrade(catalog)
    job, _, _ = updater.create_job(plan, requested_by="admin-1")

    # Crash right after persisting may_have_admitted_writes=True during rolling_back
    updater.store.save(
        job.model_copy(update={"status": "rolling_back", "may_have_admitted_writes": True})
    )
    reconciled = updater.reconcile_on_startup()
    assert reconciled is not None
    assert reconciled.status == "halted_operator_required"
    assert not any(call.startswith("restore:") for call in backend.calls)

    # New job admission must be blocked until operator explicitly runs clear_operator_halt()
    with pytest.raises(UpdaterBusyError, match="clear-halt"):
        updater.create_job(plan, requested_by="admin-1", idempotency_key="after-halt")

    updater.clear_operator_halt()
    next_job, _, should_exec = updater.create_job(
        plan, requested_by="admin-1", idempotency_key="after-clear"
    )
    assert should_exec is True
    assert next_job.status == "pending"


def test_step_one_migration_failure_rolls_back_and_rollback_verify_failure_halts(
    tmp_path: Path,
) -> None:
    installed, catalog = _two_step_catalog()
    backend = FakeRuntimeBackend(installed)
    backend.fail_migration_on.add("0.1.1")
    updater = ReleaseUpdater(backend, tmp_path / "state-ok")

    plan = updater.plan_upgrade(catalog)
    job, _, _ = updater.create_job(plan, requested_by="admin-1")
    result = updater.execute_job(job.job_id)
    assert result.status == "rolled_back"
    assert result.last_verified_version == "0.1.0"
    assert backend.live.alembic_revision == "0009_usage_event_cost"

    backend_halt = FakeRuntimeBackend(installed)
    backend_halt.fail_migration_on.add("0.1.1")
    backend_halt.fail_rollback = True
    updater_halt = ReleaseUpdater(backend_halt, tmp_path / "state-halt")
    job2, _, _ = updater_halt.create_job(plan, requested_by="admin-1")
    halted = updater_halt.execute_job(job2.job_id)
    assert halted.status == "halted_operator_required"


def test_step_two_migration_failure_rolls_back_to_verified_step_one_not_step_zero(
    tmp_path: Path,
) -> None:
    installed, catalog = _two_step_catalog()
    backend = FakeRuntimeBackend(installed)
    backend.fail_migration_on.add("0.2.0")
    updater = ReleaseUpdater(backend, tmp_path / "state")

    plan = updater.plan_upgrade(catalog)
    job, _, _ = updater.create_job(plan, requested_by="admin-1")
    result = updater.execute_job(job.job_id)

    assert result.status == "rolled_back"
    assert result.last_verified_version == "0.1.1"
    assert result.last_verified_schema == "0010_step_one"
    assert backend.live.version == "0.1.1"
    assert backend.live.alembic_revision == "0010_step_one"


def test_post_start_verification_failure_halts_without_auto_restore(tmp_path: Path) -> None:
    installed, catalog = _two_step_catalog()
    backend = FakeRuntimeBackend(installed)
    backend.fail_verify_on.add("0.2.0")
    updater = ReleaseUpdater(backend, tmp_path / "state")

    plan = updater.plan_upgrade(catalog)
    job, _, _ = updater.create_job(plan, requested_by="admin-1")
    result = updater.execute_job(job.job_id)

    assert result.status == "halted_operator_required"
    assert not any(call.startswith("restore:") for call in backend.calls)
    assert any("Manual restore checkpoint:" in line for line in result.events)


def test_refuses_in_place_job_when_backup_restore_only(tmp_path: Path) -> None:
    installed, catalog = _two_step_catalog()
    backend = FakeRuntimeBackend(installed)
    updater = ReleaseUpdater(backend, tmp_path / "state")
    plan = updater.plan_upgrade(catalog).model_copy(update={"requires_backup_restore_only": True})
    with pytest.raises(UpdaterError, match="backup restore"):
        updater.create_job(plan, requested_by="admin-1")
