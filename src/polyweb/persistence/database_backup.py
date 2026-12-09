"""Verified external SQLite + master-key backup, restore, and migration rehearsal."""

from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
import uuid
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from polyweb.models.release import BackupCheckpoint
from polyweb.persistence.database_migrations import (
    _ALEMBIC_THREAD_LOCK,
    _SQLITE_TIMEOUT_SECONDS,
    DatabaseMigrationError,
    MigrationResult,
    _apply_wal_mode,
    _close_staging,
    _connect_read_only,
    _discard_target_side_files,
    _migration_lock,
    _move_into_place,
    _revision_label,
    _revisions,
    _side_files,
    absolute_database_path,
    upgrade_database,
)

CHECKPOINT_FILENAME = "checkpoint.json"
BACKUP_DB_FILENAME = "polyweb.db"
BACKUP_KEY_FILENAME = ".secret_key"
BACKUP_SALT_FILENAME = ".secret_salt"


def sha256_file(path: Path) -> str:
    """Return the lowercase hex SHA-256 digest of ``path``."""

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _fsync_directory(directory: Path) -> None:
    if os.name == "nt":
        return
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_write_text(path: Path, text: str) -> None:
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


def _confined_file(directory: Path, filename: str) -> Path:
    """Resolve ``filename`` strictly inside ``directory`` with no traversal or symlinks."""

    if not filename or "/" in filename or "\\" in filename or filename in {".", ".."}:
        raise DatabaseMigrationError(f"unsafe checkpoint filename: {filename!r}")
    candidate = directory / filename
    if candidate.is_symlink():
        raise DatabaseMigrationError(f"checkpoint artifact must not be a symlink: {candidate}")
    resolved_dir = directory.resolve(strict=True)
    resolved_file = candidate.resolve(strict=False)
    if resolved_file.parent != resolved_dir:
        raise DatabaseMigrationError(f"checkpoint artifact escapes backup directory: {candidate}")
    return candidate


def _check_sqlite_backup(path: Path, expected_revision: str | None) -> str:
    if any(side.exists() for side in _side_files(path)):
        raise DatabaseMigrationError(
            f"backup database must not depend on WAL/journal files: {path}"
        )
    with closing(_connect_read_only(path)) as connection:
        integrity = connection.execute("PRAGMA integrity_check").fetchall()
        if integrity != [("ok",)]:
            raise DatabaseMigrationError(f"backup SQLite integrity check failed: {path}")
        revision = _revision_label(_revisions(connection))
        if revision is None:
            raise DatabaseMigrationError(f"backup SQLite has no Alembic revision: {path}")
        if expected_revision is not None and revision != expected_revision:
            raise DatabaseMigrationError(
                f"backup revision {revision} does not match expected {expected_revision}"
            )
        return revision


def _assert_external_output(database: Path, output_dir: Path) -> None:
    resolved_out = output_dir.resolve(strict=False)
    resolved_live = database.parent.resolve(strict=False)
    if resolved_out == resolved_live or resolved_out.is_relative_to(resolved_live):
        raise DatabaseMigrationError(
            "backup output directory must be outside the live database directory"
        )


def _snapshot_sqlite_only(db_path: Path, target_db: Path) -> str:
    with (
        closing(_connect_read_only(db_path)) as source,
        closing(sqlite3.connect(target_db, timeout=_SQLITE_TIMEOUT_SECONDS)) as target,
    ):
        live_revision = _revision_label(_revisions(source))
        if live_revision is None:
            raise DatabaseMigrationError(f"live database has no Alembic revision: {db_path}")
        source.backup(target)
    _close_staging(target_db)
    return _check_sqlite_backup(target_db, live_revision)


def _copy_and_fsync(src: Path, dst: Path, *, mode: int | None = None) -> None:
    """Copy ``src`` to ``dst`` atomically with optional mode and fsync before returning."""

    with src.open("rb") as source:
        if mode is not None and os.name != "nt":
            fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
            with os.fdopen(fd, "wb") as target:
                shutil.copyfileobj(source, target)
                target.flush()
                os.fsync(target.fileno())
            return
        with dst.open("wb") as target:
            shutil.copyfileobj(source, target)
            target.flush()
            os.fsync(target.fileno())


def _copy_optional_key_files(
    encryption_key_file: Path | None, dest_dir: Path
) -> tuple[str | None, str | None, str | None, str | None]:
    if encryption_key_file is None:
        return None, None, None, None
    key_src = encryption_key_file.expanduser().resolve(strict=False)
    if not key_src.is_file():
        raise DatabaseMigrationError(f"encryption key file does not exist: {key_src}")
    key_dst = dest_dir / BACKUP_KEY_FILENAME
    _copy_and_fsync(key_src, key_dst, mode=0o600)
    key_sha = sha256_file(key_dst)

    salt_src = key_src.with_name(BACKUP_SALT_FILENAME)
    if salt_src.is_file():
        salt_dst = dest_dir / BACKUP_SALT_FILENAME
        _copy_and_fsync(salt_src, salt_dst, mode=0o600)
        return BACKUP_KEY_FILENAME, key_sha, BACKUP_SALT_FILENAME, sha256_file(salt_dst)
    return BACKUP_KEY_FILENAME, key_sha, None, None


def backup_database_with_key(
    database: str | Path,
    output_dir: str | Path,
    *,
    encryption_key_file: Path | None = None,
) -> BackupCheckpoint:
    """Create and verify a SQLite Backup API snapshot plus master-key checkpoint."""

    db_path = absolute_database_path(database)
    if not db_path.is_file():
        raise DatabaseMigrationError(f"database does not exist: {db_path}")
    dest_dir = Path(output_dir).expanduser().resolve(strict=False)
    _assert_external_output(db_path, dest_dir)
    if (dest_dir / CHECKPOINT_FILENAME).exists():
        raise DatabaseMigrationError(f"backup checkpoint already exists in {dest_dir}")
    dest_dir.mkdir(parents=True, exist_ok=True)

    backup_db = dest_dir / BACKUP_DB_FILENAME
    try:
        verified_revision = _snapshot_sqlite_only(db_path, backup_db)
    except (OSError, sqlite3.Error) as error:
        raise DatabaseMigrationError(
            f"failed to back up database to {backup_db}: {error}"
        ) from error

    key_name, key_sha, salt_name, salt_sha = _copy_optional_key_files(encryption_key_file, dest_dir)
    checkpoint = BackupCheckpoint(
        created_at=datetime.now(UTC).isoformat(),
        database_filename=BACKUP_DB_FILENAME,
        database_sha256=sha256_file(backup_db),
        alembic_revision=verified_revision,
        key_filename=key_name,
        key_sha256=key_sha,
        salt_filename=salt_name,
        salt_sha256=salt_sha,
    )
    _atomic_write_text(dest_dir / CHECKPOINT_FILENAME, checkpoint.model_dump_json(indent=2) + "\n")
    return checkpoint


def _verify_optional_file(
    directory: Path, filename: str | None, expected_sha: str | None, label: str
) -> None:
    if filename is None and expected_sha is None:
        return
    if filename is None or expected_sha is None:
        raise DatabaseMigrationError(
            f"checkpoint {label} metadata is incomplete (filename and SHA-256 must match)"
        )
    file_path = _confined_file(directory, filename)
    if not file_path.is_file():
        raise DatabaseMigrationError(f"checkpoint {label} missing: {file_path}")
    if sha256_file(file_path) != expected_sha:
        raise DatabaseMigrationError(f"checkpoint {label} SHA-256 mismatch: {file_path}")


def _verify_database_file(
    directory: Path,
    checkpoint: BackupCheckpoint,
    expected_db_sha256: str | None,
    expected_revision: str | None,
) -> None:
    db_file = _confined_file(directory, checkpoint.database_filename)
    if not db_file.is_file():
        raise DatabaseMigrationError(f"checkpoint database file missing: {db_file}")
    actual_db_sha = sha256_file(db_file)
    if actual_db_sha != checkpoint.database_sha256:
        raise DatabaseMigrationError(f"checkpoint database SHA-256 mismatch: {db_file}")
    if expected_db_sha256 is not None and actual_db_sha != expected_db_sha256:
        raise DatabaseMigrationError("checkpoint database SHA-256 does not match journal record")
    if expected_revision is not None and checkpoint.alembic_revision != expected_revision:
        raise DatabaseMigrationError("checkpoint Alembic revision does not match journal record")
    _check_sqlite_backup(db_file, checkpoint.alembic_revision)


def verify_backup_checkpoint(
    backup_dir: str | Path,
    *,
    expected_db_sha256: str | None = None,
    expected_key_sha256: str | None = None,
    expected_revision: str | None = None,
) -> BackupCheckpoint:
    """Verify checkpoint metadata, confinement, hashes, SQLite integrity, and journal bindings."""

    directory = Path(backup_dir).expanduser().resolve(strict=False)
    if not directory.is_dir():
        raise DatabaseMigrationError(f"backup directory missing: {directory}")
    meta_path = _confined_file(directory, CHECKPOINT_FILENAME)
    if not meta_path.is_file():
        raise DatabaseMigrationError(f"checkpoint metadata missing: {meta_path}")
    try:
        checkpoint = BackupCheckpoint.model_validate_json(meta_path.read_text(encoding="utf-8"))
    except Exception as error:
        raise DatabaseMigrationError(f"invalid checkpoint metadata: {error}") from error

    _verify_database_file(directory, checkpoint, expected_db_sha256, expected_revision)
    _verify_optional_file(
        directory, checkpoint.key_filename, checkpoint.key_sha256, "encryption key"
    )
    if expected_key_sha256 is not None and checkpoint.key_sha256 != expected_key_sha256:
        raise DatabaseMigrationError("checkpoint encryption key SHA-256 does not match journal")
    _verify_optional_file(directory, checkpoint.salt_filename, checkpoint.salt_sha256, "key salt")
    return checkpoint


def _stage_file(src: Path, dst: Path, label: str, *, mode: int | None = None) -> Path:
    dst.parent.mkdir(parents=True, exist_ok=True)
    staged = dst.with_name(f".{dst.name}.restore-{uuid.uuid4().hex[:8]}")
    try:
        _copy_and_fsync(src, staged, mode=mode)
    except OSError as error:
        staged.unlink(missing_ok=True)
        raise DatabaseMigrationError(f"failed to stage {label} for {dst}: {error}") from error
    return staged


def _stage_optional_key_files(
    directory: Path,
    checkpoint: BackupCheckpoint,
    encryption_key_file: Path | None,
) -> tuple[tuple[Path, Path] | None, tuple[Path, Path] | None]:
    if checkpoint.key_filename is None:
        return None, None
    if encryption_key_file is None:
        raise DatabaseMigrationError(
            "checkpoint contains an encryption key, but no encryption_key_file target was given"
        )
    key_dst = encryption_key_file.expanduser().resolve(strict=False)
    staged_key = (
        _stage_file(
            _confined_file(directory, checkpoint.key_filename),
            key_dst,
            "key",
            mode=0o600,
        ),
        key_dst,
    )
    if checkpoint.salt_filename is None:
        return staged_key, None
    salt_dst = key_dst.with_name(BACKUP_SALT_FILENAME)
    try:
        staged_salt = (
            _stage_file(
                _confined_file(directory, checkpoint.salt_filename),
                salt_dst,
                "salt",
                mode=0o600,
            ),
            salt_dst,
        )
    except Exception:
        staged_key[0].unlink(missing_ok=True)
        raise
    return staged_key, staged_salt


def _cleanup_staged_files(
    staged_db: Path | None,
    staged_key: tuple[Path, Path] | None,
    staged_salt: tuple[Path, Path] | None,
) -> None:
    if staged_db is not None:
        staged_db.unlink(missing_ok=True)
    for pair in (staged_key, staged_salt):
        if pair is not None:
            pair[0].unlink(missing_ok=True)


def _commit_staged_restore(
    staged_db: Path,
    target_db: Path,
    expected_db_sha: str,
    staged_key: tuple[Path, Path] | None,
    staged_salt: tuple[Path, Path] | None,
) -> None:
    _close_staging(staged_db)
    if sha256_file(staged_db) != expected_db_sha:
        raise DatabaseMigrationError("staged restore database SHA-256 mismatch")
    _discard_target_side_files(target_db)
    _move_into_place(staged_db, target_db)
    _apply_wal_mode(target_db)
    dirs_to_sync: list[Path] = [target_db.parent]
    for pair in (staged_key, staged_salt):
        if pair is not None:
            os.replace(pair[0], pair[1])
            if pair[1].parent not in dirs_to_sync:
                dirs_to_sync.append(pair[1].parent)
    for directory in dirs_to_sync:
        _fsync_directory(directory)


def restore_database_with_key(
    backup_dir: str | Path,
    database: str | Path,
    *,
    encryption_key_file: Path | None = None,
    expected_db_sha256: str | None = None,
    expected_key_sha256: str | None = None,
    expected_revision: str | None = None,
) -> BackupCheckpoint:
    """Restore a verified SQLite + key checkpoint cleanly, clearing stale WAL side files."""

    directory = Path(backup_dir).expanduser().resolve(strict=False)
    checkpoint = verify_backup_checkpoint(
        directory,
        expected_db_sha256=expected_db_sha256,
        expected_key_sha256=expected_key_sha256,
        expected_revision=expected_revision,
    )
    target_db = absolute_database_path(database)
    target_db.parent.mkdir(parents=True, exist_ok=True)

    with _ALEMBIC_THREAD_LOCK, _migration_lock(target_db):
        staged_db: Path | None = None
        staged_key: tuple[Path, Path] | None = None
        staged_salt: tuple[Path, Path] | None = None
        try:
            staged_db = _stage_file(
                _confined_file(directory, checkpoint.database_filename), target_db, "database"
            )
            staged_key, staged_salt = _stage_optional_key_files(
                directory, checkpoint, encryption_key_file
            )
            _commit_staged_restore(
                staged_db, target_db, checkpoint.database_sha256, staged_key, staged_salt
            )
        except Exception as error:
            _cleanup_staged_files(staged_db, staged_key, staged_salt)
            if isinstance(error, DatabaseMigrationError):
                raise
            raise DatabaseMigrationError(
                f"failed to restore database {target_db}: {error}"
            ) from error
    return checkpoint


def snapshot_database_for_rehearsal(database: str | Path, work_dir: str | Path) -> Path:
    """Copy the live database into ``work_dir`` without running any host migration."""

    db_path = absolute_database_path(database)
    rehearsal_root = Path(work_dir).expanduser().resolve(strict=False)
    rehearsal_root.mkdir(parents=True, exist_ok=True)
    target_db = rehearsal_root / BACKUP_DB_FILENAME
    _snapshot_sqlite_only(db_path, target_db)
    return target_db


def rehearse_database_upgrade(database: str | Path, work_dir: str | Path) -> MigrationResult:
    """Copy the live database into ``work_dir`` and test upgrading to current code head."""

    rehearsal_db = snapshot_database_for_rehearsal(database, work_dir)
    return upgrade_database(rehearsal_db, auto_upgrade=True)


__all__ = [
    "BACKUP_DB_FILENAME",
    "BACKUP_KEY_FILENAME",
    "BACKUP_SALT_FILENAME",
    "CHECKPOINT_FILENAME",
    "backup_database_with_key",
    "rehearse_database_upgrade",
    "restore_database_with_key",
    "sha256_file",
    "snapshot_database_for_rehearsal",
    "verify_backup_checkpoint",
]
