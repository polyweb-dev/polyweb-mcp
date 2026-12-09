"""Crash-safe host release updater state machine, host lock, and restart reconciler."""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import uuid
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO, Protocol

from polyweb.models.release import (
    BackupCheckpoint,
    ChannelIndex,
    InstalledState,
    JobStatus,
    PublishedChannel,
    StepCheckpoint,
    UpdateJobRecord,
    UpgradePlan,
    UpgradeStep,
)
from polyweb.services.release_planner import resolve_upgrade_plan

ACTIVE_JOB_STATUSES: frozenset[JobStatus] = frozenset(
    {
        "pending",
        "preflight",
        "quiescing",
        "backing_up",
        "migrating",
        "starting",
        "verifying",
        "step_verified",
        "rolling_back",
    }
)


class UpdaterError(RuntimeError):
    """Base error for host updater failures."""


class UpdaterBusyError(UpdaterError):
    """Raised when another active job or uncleared operator halt blocks admission."""


class UpdaterConflictError(UpdaterError):
    """Raised when an idempotency key is reused for a different actor, target, or channel."""


class RuntimeBackend(Protocol):
    """Narrow host-side execution boundary (Docker Compose in prod, fake in unit tests)."""

    def inspect_installed(self) -> InstalledState: ...
    def check_disk_space(self, required_bytes: int) -> None: ...
    def pull_image(self, image_ref: str) -> None: ...
    def rehearse_chain(self, steps: list[UpgradeStep]) -> None: ...
    def quiesce_writers(self) -> None: ...
    def create_backup(self, step_dir: Path) -> BackupCheckpoint: ...
    def run_migration(self, job_id: str, step_index: int, step: UpgradeStep) -> str: ...
    def start_stack(self, backend_image: str, ui_image: str) -> None: ...
    def verify_stack(self, step: UpgradeStep) -> None: ...
    def verify_rollback_stack(self, backend_image: str, ui_image: str, schema: str) -> None: ...
    def restore_backup(
        self,
        backup_dir: Path,
        *,
        expected_db_sha256: str,
        expected_key_sha256: str | None,
        expected_revision: str,
    ) -> BackupCheckpoint: ...


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _fsync_directory(directory: Path) -> None:
    if os.name == "nt":
        return
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    staging = path.with_name(f".{path.name}.tmp-{uuid.uuid4().hex[:8]}")
    try:
        with staging.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(staging, path)
        _fsync_directory(path.parent)
    except OSError:
        staging.unlink(missing_ok=True)
        raise


def _try_lock_file(handle: BinaryIO) -> bool:
    handle.seek(0)
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _unlock_file(handle: BinaryIO) -> None:
    handle.seek(0)
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


class HostUpdaterLock:
    """Single-writer non-blocking OS lock file preventing overlapping upgrades."""

    def __init__(self, lock_path: Path) -> None:
        self._lock_path = lock_path

    @contextmanager
    def acquire(self) -> Generator[None, None, None]:
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock_path.open("a+b") as handle:
            if handle.seek(0, os.SEEK_END) == 0:
                handle.write(b"0")
                handle.flush()
            if not _try_lock_file(handle):
                raise UpdaterBusyError("another Polyweb update is already in progress")
            try:
                yield
            finally:
                _unlock_file(handle)


class JobJournalStore:
    """Durable, fsynced JSON store for update jobs and job-scoped progress tokens."""

    def __init__(self, state_dir: Path) -> None:
        self._state_dir = state_dir
        self._jobs_dir = state_dir / "jobs"
        self._tokens_dir = state_dir / "tokens"
        self._latest_path = state_dir / "latest_job.txt"

    def save(self, job: UpdateJobRecord) -> UpdateJobRecord:
        self._jobs_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write(self._jobs_dir / f"{job.job_id}.json", job.model_dump_json(indent=2) + "\n")
        _atomic_write(self._latest_path, job.job_id + "\n")
        return job

    def load(self, job_id: str) -> UpdateJobRecord | None:
        path = self._jobs_dir / f"{job_id}.json"
        if not path.is_file():
            return None
        return UpdateJobRecord.model_validate_json(path.read_text(encoding="utf-8"))

    def load_latest(self) -> UpdateJobRecord | None:
        if not self._latest_path.is_file():
            return None
        job_id = self._latest_path.read_text(encoding="utf-8").strip()
        return self.load(job_id) if job_id else None

    def find_by_idempotency(self, idempotency_key: str) -> UpdateJobRecord | None:
        if not self._jobs_dir.is_dir():
            return None
        for entry in sorted(self._jobs_dir.glob("*.json"), reverse=True):
            job = UpdateJobRecord.model_validate_json(entry.read_text(encoding="utf-8"))
            if job.idempotency_key == idempotency_key:
                return job
        return None

    def issue_progress_token(self, job_id: str) -> str:
        """Create a job-scoped bearer token stored as a SHA-256 digest (survives API restart)."""

        token = secrets.token_urlsafe(32)
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        _atomic_write(self._tokens_dir / f"{job_id}.sha256", digest + "\n")
        return token

    def verify_progress_token(self, job_id: str, token: str | None) -> bool:
        if not token:
            return False
        path = self._tokens_dir / f"{job_id}.sha256"
        if not path.is_file():
            return False
        expected = path.read_text(encoding="utf-8").strip()
        actual = hashlib.sha256(token.encode("utf-8")).hexdigest()
        return hmac.compare_digest(expected, actual)


def _with_update(
    job: UpdateJobRecord,
    *,
    status: JobStatus | None = None,
    event: str | None = None,
    error: str | None = None,
    may_have_admitted_writes: bool | None = None,
    halt_cleared_at: str | None = None,
    current_step_index: int | None = None,
    last_verified_version: str | None = None,
    last_verified_backend_image: str | None = None,
    last_verified_ui_image: str | None = None,
    last_verified_schema: str | None = None,
    checkpoints: list[StepCheckpoint] | None = None,
) -> UpdateJobRecord:
    updates: dict[str, object] = {"updated_at": _utc_now()}
    if event:
        updates["events"] = [*job.events, f"[{_utc_now()}] {event}"]
    optional_fields: dict[str, object] = {
        "status": status,
        "error": error,
        "may_have_admitted_writes": may_have_admitted_writes,
        "halt_cleared_at": halt_cleared_at,
        "current_step_index": current_step_index,
        "last_verified_version": last_verified_version,
        "last_verified_backend_image": last_verified_backend_image,
        "last_verified_ui_image": last_verified_ui_image,
        "last_verified_schema": last_verified_schema,
        "checkpoints": checkpoints,
    }
    updates.update({k: v for k, v in optional_fields.items() if v is not None})
    return job.model_copy(update=updates)


def _unverified_checkpoint_for_step(job: UpdateJobRecord) -> StepCheckpoint | None:
    """Return the pre-image checkpoint for ``job.current_step_index`` ONLY if still unverified."""

    for cp in reversed(job.checkpoints):
        if (
            cp.step_index == job.current_step_index
            and cp.verified_at is None
            and cp.schema_before == job.last_verified_schema
        ):
            return cp
    return None


class ReleaseUpdater:
    """Orchestrates verified multi-step upgrades with pre-traffic rollback and reconciliation."""

    def __init__(
        self,
        backend: RuntimeBackend,
        state_dir: Path,
        *,
        backups_root: Path | None = None,
        min_free_bytes: int = 512 * 1024 * 1024,
    ) -> None:
        self._backend = backend
        self._state_dir = state_dir
        self._backups_root = backups_root or (state_dir / "backups")
        self._min_free_bytes = min_free_bytes
        self._lock = HostUpdaterLock(state_dir / "updater.lock")
        self._store = JobJournalStore(state_dir)

    @property
    def store(self) -> JobJournalStore:
        return self._store

    def plan_upgrade(
        self,
        catalog: ChannelIndex,
        *,
        target_version: str | None = None,
        channel: PublishedChannel | None = None,
    ) -> UpgradePlan:
        installed = self._backend.inspect_installed()
        return resolve_upgrade_plan(
            installed, catalog, target_version=target_version, channel=channel
        )

    def clear_operator_halt(self) -> UpdateJobRecord | None:
        """Explicitly acknowledge an operator-required halt so future upgrades may be admitted."""

        with self._lock.acquire():
            latest = self._store.load_latest()
            if latest is None or latest.status != "halted_operator_required":
                return latest
            return self._store.save(
                _with_update(
                    latest,
                    halt_cleared_at=_utc_now(),
                    event="Operator explicitly cleared halt gate.",
                )
            )

    @staticmethod
    def _validate_idempotent_replay(
        existing: UpdateJobRecord, plan: UpgradePlan, requested_by: str, key: str
    ) -> None:
        if (
            existing.requested_by != requested_by
            or existing.target_version != plan.target_version
            or existing.channel != plan.channel
        ):
            raise UpdaterConflictError(
                f"idempotency_key {key!r} already bound to a different update request"
            )

    def _assert_can_admit(self, plan: UpgradePlan) -> None:
        latest = self._store.load_latest()
        if latest is not None and latest.status in ACTIVE_JOB_STATUSES:
            raise UpdaterBusyError(f"active update job {latest.job_id} is in state {latest.status}")
        if (
            latest is not None
            and latest.status == "halted_operator_required"
            and latest.halt_cleared_at is None
        ):
            raise UpdaterBusyError(
                f"deployment is halted after job {latest.job_id}; "
                "operator must run `polyweb-updater clear-halt` before admitting new upgrades"
            )
        if plan.requires_backup_restore_only:
            raise UpdaterError(
                "upgrade plan requires an explicit backup restore instead of in-place upgrade"
            )

    def create_job(
        self,
        plan: UpgradePlan,
        *,
        requested_by: str,
        idempotency_key: str | None = None,
    ) -> tuple[UpdateJobRecord, str | None, bool]:
        """Atomically admit a new job under the host lock.

        Returns ``(job, progress_token, should_execute)``. Exact idempotent
        retries return ``(existing, None, False)`` without rotating the original
        client's progress token or re-executing a completed job.
        """

        key = idempotency_key or uuid.uuid4().hex
        with self._lock.acquire():
            existing = self._store.find_by_idempotency(key)
            if existing is not None:
                self._validate_idempotent_replay(existing, plan, requested_by, key)
                return existing, None, False
            self._assert_can_admit(plan)

            now = _utc_now()
            job = UpdateJobRecord(
                job_id=f"upd-{uuid.uuid4().hex[:12]}",
                idempotency_key=key,
                requested_by=requested_by,
                channel=plan.channel,
                target_version=plan.target_version,
                status="pending",
                created_at=now,
                updated_at=now,
                last_verified_version=plan.installed.version,
                last_verified_backend_image=plan.installed.backend_digest,
                last_verified_ui_image=plan.installed.ui_digest,
                last_verified_schema=plan.installed.alembic_revision,
                steps=list(plan.steps),
                events=[
                    f"[{now}] Job created for {plan.installed.version} -> {plan.target_version}"
                ],
            )
            self._store.save(job)
            token = self._store.issue_progress_token(job.job_id)
            return job, token, True

    def _run_preflight(self, job: UpdateJobRecord) -> UpdateJobRecord:
        job = self._store.save(_with_update(job, status="preflight", event="Running preflight"))
        self._backend.check_disk_space(self._min_free_bytes)
        pulled: set[str] = set()
        for step in job.steps:
            for ref in (step.backend_image, step.ui_image):
                if ref not in pulled:
                    self._backend.pull_image(ref)
                    pulled.add(ref)
        if any(step.requires_migration for step in job.steps):
            self._backend.rehearse_chain(list(job.steps))
        return self._store.save(
            _with_update(job, event="Preflight complete: images pulled and migrations rehearsed")
        )

    def _restart_last_verified_without_restore(
        self, job: UpdateJobRecord, reason: str
    ) -> UpdateJobRecord:
        """Restart and verify the last known-good stack without modifying SQLite."""

        try:
            job = self._store.save(
                _with_update(
                    job,
                    may_have_admitted_writes=True,
                    event="Marking write-exposure fence open before restarting verified stack",
                )
            )
            self._backend.start_stack(job.last_verified_backend_image, job.last_verified_ui_image)
            self._backend.verify_rollback_stack(
                job.last_verified_backend_image,
                job.last_verified_ui_image,
                job.last_verified_schema,
            )
            return self._store.save(
                _with_update(
                    job,
                    status="failed",
                    error=reason,
                    event=(
                        f"Pre-migration failure ({reason}); restarted verified release "
                        f"{job.last_verified_version}"
                    ),
                )
            )
        except Exception as restart_error:
            return self._store.save(
                _with_update(
                    job,
                    status="halted_operator_required",
                    error=f"{reason}; stack recovery failed: {restart_error}",
                    event=f"Failed to restart verified stack: {restart_error}",
                )
            )

    def _rollback_step(
        self, job: UpdateJobRecord, checkpoint: StepCheckpoint | None, reason: str
    ) -> UpdateJobRecord:
        # Safety invariant: NEVER auto-restore once write exposure may have occurred.
        if job.may_have_admitted_writes:
            recovery_hint = ""
            if checkpoint is not None:
                recovery_hint = (
                    f" Manual restore checkpoint: {checkpoint.backup_dir} "
                    f"(backend={checkpoint.previous_backend_image}, "
                    f"ui={checkpoint.previous_ui_image})."
                )
            return self._store.save(
                _with_update(
                    job,
                    status="halted_operator_required",
                    error=reason,
                    event=(
                        "Refused automatic restore because write exposure may have occurred "
                        "after starting the stack; operator decision required before restoring."
                        f"{recovery_hint}"
                    ),
                )
            )
        job = self._store.save(
            _with_update(
                job,
                status="rolling_back",
                error=reason,
                event=f"Step failed ({reason}); rolling back to {job.last_verified_version}",
            )
        )
        try:
            self._backend.quiesce_writers()
            if checkpoint is not None:
                self._backend.restore_backup(
                    Path(checkpoint.backup_dir),
                    expected_db_sha256=checkpoint.db_sha256,
                    expected_key_sha256=checkpoint.key_sha256,
                    expected_revision=checkpoint.schema_before,
                )
            # Persist write-exposure marker BEFORE starting the rolled-back stack so
            # a crash during start/verify can NEVER restore the checkpoint again.
            job = self._store.save(
                _with_update(
                    job,
                    may_have_admitted_writes=True,
                    event="Persisted write-exposure fence before starting rolled-back stack",
                )
            )
            self._backend.start_stack(job.last_verified_backend_image, job.last_verified_ui_image)
            self._backend.verify_rollback_stack(
                job.last_verified_backend_image,
                job.last_verified_ui_image,
                job.last_verified_schema,
            )
            return self._store.save(
                _with_update(
                    job,
                    status="rolled_back",
                    event=(
                        f"Restored and verified last known-good release {job.last_verified_version}"
                    ),
                )
            )
        except Exception as rollback_error:
            return self._store.save(
                _with_update(
                    job,
                    status="halted_operator_required",
                    error=f"{reason}; rollback failed: {rollback_error}",
                    event=f"Rollback failed: {rollback_error}; manual operator recovery required",
                )
            )

    def _execute_step(self, job: UpdateJobRecord, index: int, step: UpgradeStep) -> UpdateJobRecord:
        job = self._store.save(
            _with_update(
                job,
                status="quiescing",
                current_step_index=index,
                event=f"Step {index + 1}/{len(job.steps)}: quiescing writers for {step.to_version}",
            )
        )
        try:
            self._backend.quiesce_writers()
            step_backup_dir = self._backups_root / job.job_id / f"step-{index}-{step.from_version}"
            job = self._store.save(
                _with_update(
                    job,
                    status="backing_up",
                    event=f"Creating external backup checkpoint at {step_backup_dir}",
                )
            )
            backup = self._backend.create_backup(step_backup_dir)
            if backup.alembic_revision != job.last_verified_schema:
                raise UpdaterError(
                    f"backup revision {backup.alembic_revision} does not match "
                    f"last verified schema {job.last_verified_schema}"
                )
            checkpoint = StepCheckpoint(
                step_index=index,
                from_version=step.from_version,
                to_version=step.to_version,
                backup_dir=str(step_backup_dir),
                db_sha256=backup.database_sha256,
                key_sha256=backup.key_sha256,
                schema_before=backup.alembic_revision,
                previous_backend_image=job.last_verified_backend_image,
                previous_ui_image=job.last_verified_ui_image,
            )
            checkpoints = [*job.checkpoints, checkpoint]
            # Writers are quiesced and the verified backup captures any earlier writes,
            # so automatic restore is safe until the new stack starts below.
            job = self._store.save(
                _with_update(job, checkpoints=checkpoints, may_have_admitted_writes=False)
            )
        except Exception as prep_error:
            return self._restart_last_verified_without_restore(job, str(prep_error))

        try:
            schema_after = backup.alembic_revision
            if step.requires_migration:
                job = self._store.save(
                    _with_update(
                        job,
                        status="migrating",
                        event=f"Running target-image migration to {step.expected_alembic_revision}",
                    )
                )
                schema_after = self._backend.run_migration(job.job_id, index, step)
            if schema_after != step.expected_alembic_revision:
                raise UpdaterError(
                    f"schema revision {schema_after} != expected {step.expected_alembic_revision}"
                )

            # Compose `up -d` publishes service ports immediately, so persist the
            # exposure fence BEFORE starting the stack; post-start failures halt
            # safely for operator recovery rather than silently overwriting writes.
            job = self._store.save(
                _with_update(
                    job,
                    status="starting",
                    may_have_admitted_writes=True,
                    event=f"Starting digest-pinned stack for {step.to_version}",
                )
            )
            self._backend.start_stack(step.backend_image, step.ui_image)

            job = self._store.save(
                _with_update(
                    job,
                    status="verifying",
                    event=(
                        "Verifying API, MCP, UI build-info, digests, and schema for "
                        f"{step.to_version}"
                    ),
                )
            )
            self._backend.verify_stack(step)
        except Exception as step_error:
            return self._rollback_step(job, checkpoint, str(step_error))

        verified_cp = checkpoint.model_copy(
            update={"schema_after": schema_after, "verified_at": _utc_now()}
        )
        checkpoints[-1] = verified_cp
        return self._store.save(
            _with_update(
                job,
                status="step_verified",
                checkpoints=checkpoints,
                last_verified_version=step.to_version,
                last_verified_backend_image=step.backend_image,
                last_verified_ui_image=step.ui_image,
                last_verified_schema=schema_after,
                event=f"Verified release {step.to_version} (schema {schema_after})",
            )
        )

    def fail_pending_job(self, job_id: str, reason: str) -> UpdateJobRecord | None:
        """Mark a stranded ``pending`` job as ``failed`` if execution never began."""

        job = self._store.load(job_id)
        if job is None or job.status != "pending":
            return job
        return self._store.save(
            _with_update(
                job,
                status="failed",
                error=reason,
                event=f"Background execution failed before starting: {reason}",
            )
        )

    def execute_job(self, job_id: str) -> UpdateJobRecord:
        """Acquire the host lock and execute every step of ``job_id`` sequentially."""

        with self._lock.acquire():
            job = self._store.load(job_id)
            if job is None:
                raise UpdaterError(f"unknown job id: {job_id}")
            if job.status != "pending":
                return job
            if not job.steps:
                return self._store.save(
                    _with_update(
                        job,
                        status="completed",
                        may_have_admitted_writes=True,
                        event="No upgrade steps required; already at target.",
                    )
                )
            try:
                job = self._run_preflight(job)
            except Exception as preflight_error:
                return self._store.save(
                    _with_update(
                        job,
                        status="failed",
                        error=str(preflight_error),
                        event=f"Preflight failed before touching production: {preflight_error}",
                    )
                )

            for idx, step in enumerate(job.steps):
                job = self._execute_step(job, idx, step)
                if job.status != "step_verified":
                    return job

            return self._store.save(
                _with_update(
                    job,
                    status="completed",
                    may_have_admitted_writes=True,
                    event=f"Upgrade completed cleanly at {job.last_verified_version}",
                )
            )

    def _finalize_verified_target(
        self, job: UpdateJobRecord, final_step: UpgradeStep
    ) -> UpdateJobRecord:
        self._backend.verify_stack(final_step)
        return self._store.save(
            _with_update(
                job,
                status="completed",
                may_have_admitted_writes=True,
                last_verified_version=final_step.to_version,
                last_verified_backend_image=final_step.backend_image,
                last_verified_ui_image=final_step.ui_image,
                last_verified_schema=final_step.expected_alembic_revision,
                event="Reconciled interrupted job: full target verification succeeded.",
            )
        )

    def _reconcile_step_verified(self, job: UpdateJobRecord) -> UpdateJobRecord:
        if bool(job.steps) and job.current_step_index == len(job.steps) - 1:
            try:
                return self._finalize_verified_target(job, job.steps[-1])
            except Exception as error:
                return self._store.save(
                    _with_update(
                        job,
                        status="halted_operator_required",
                        error=f"final target verification failed on reconcile: {error}",
                    )
                )
        return self._restart_last_verified_without_restore(
            job,
            f"interrupted cleanly after verified milestone {job.last_verified_version}; "
            "database preserved at verified revision",
        )

    def _try_finalize_verifying(self, job: UpdateJobRecord) -> UpdateJobRecord | None:
        if job.status != "verifying" or not job.steps:
            return None
        if job.current_step_index != len(job.steps) - 1:
            return None
        try:
            return self._finalize_verified_target(job, job.steps[-1])
        except Exception:
            return None

    def reconcile_on_startup(self) -> UpdateJobRecord | None:
        """Reconcile an interrupted job strictly by durable phase and verified live state."""

        with self._lock.acquire():
            job = self._store.load_latest()
            if job is None or job.status not in ACTIVE_JOB_STATUSES:
                return job
            if job.status in {"pending", "preflight"}:
                return self._store.save(
                    _with_update(
                        job,
                        status="failed",
                        error="updater restarted before cutover began",
                        event="Reconciled pre-cutover crash cleanly; safe to retry.",
                    )
                )
            if job.status in {"quiescing", "backing_up"}:
                return self._restart_last_verified_without_restore(
                    job, f"updater restarted during {job.status} before migration"
                )
            if job.status == "step_verified":
                return self._reconcile_step_verified(job)
            finalized = self._try_finalize_verifying(job)
            if finalized is not None:
                return finalized
            checkpoint = _unverified_checkpoint_for_step(job)
            return self._rollback_step(
                job,
                checkpoint,
                f"updater restarted during {job.status} at step {job.current_step_index}",
            )


__all__ = [
    "ACTIVE_JOB_STATUSES",
    "HostUpdaterLock",
    "JobJournalStore",
    "ReleaseUpdater",
    "RuntimeBackend",
    "UpdaterBusyError",
    "UpdaterConflictError",
    "UpdaterError",
]
