"""Command-line migration, backup, and rehearsal operations for the Polyweb SQLite database."""

from __future__ import annotations

import argparse
import sqlite3
import sys
import tempfile
from pathlib import Path

from polyweb.configuration.config import Settings
from polyweb.configuration.database import (
    DB_ENV_VAR,
    DEFAULT_DB_FILENAME,
    resolve_cache_database_path,
    resolve_database_path,
)
from polyweb.persistence.cache import ensure_cache_database
from polyweb.persistence.database_backup import (
    backup_database_with_key,
    rehearse_database_upgrade,
    restore_database_with_key,
    verify_backup_checkpoint,
)
from polyweb.persistence.database_migrations import (
    DatabaseMigrationError,
    DatabaseResetRequired,
    database_reset_message,
    database_status,
    upgrade_database,
)


def _selected_database(explicit: Path | None) -> Path:
    """Resolve the target database through the shared precedence rule.

    Precedence: the process ``POLYWEB_DB`` variable, an explicit ``--database``
    argument, the local environment file, then the filename default.
    """

    return resolve_database_path(explicit)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="polyweb-db",
        description="Inspect, back up, rehearse, restore, or upgrade the Polyweb SQLite schema.",
    )
    parser.add_argument(
        "--database",
        type=Path,
        help=(
            f"database path; {DB_ENV_VAR} takes precedence when set "
            f"(default: {DEFAULT_DB_FILENAME})"
        ),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("status", help="inspect revision and schema without changing data")
    subparsers.add_parser(
        "upgrade",
        help="create a missing/empty database or upgrade a known revision to head",
    )
    backup_parser = subparsers.add_parser(
        "backup",
        help="write a verified SQLite Backup API snapshot and optional key checkpoint",
    )
    backup_parser.add_argument("--out", type=Path, required=True, help="external backup directory")
    backup_parser.add_argument("--key-file", type=Path, default=None, help="master key file path")
    verify_parser = subparsers.add_parser(
        "verify-backup",
        help="verify checkpoint SHA-256 hashes, SQLite integrity, and Alembic revision",
    )
    verify_parser.add_argument("--dir", type=Path, required=True, help="backup directory to verify")
    restore_parser = subparsers.add_parser(
        "restore",
        help="restore a verified backup checkpoint (clears stale WAL side files)",
    )
    restore_parser.add_argument("--dir", type=Path, required=True, help="backup directory")
    restore_parser.add_argument("--key-file", type=Path, default=None, help="target key file path")
    subparsers.add_parser(
        "rehearse",
        help="copy the live database to a temp directory and rehearse upgrading to head",
    )
    return parser


def _status(database: Path) -> int:
    status = database_status(database)
    revision = status.current_revision or "unversioned"
    print(f"Database: {status.database}")
    print(f"Revision: {revision} (head: {status.head_revision})")
    if status.schema_valid:
        print("Schema: valid")
        return 0
    reset_message = database_reset_message(database)
    if reset_message is not None:
        print("Schema: reset required")
        print(reset_message, file=sys.stderr)
        return 1
    if status.current_revision is None:
        print("Schema: not created (will be created on first start)")
        return 1
    print(
        "Schema: upgrade required"
        if status.current_revision != status.head_revision
        else "Schema: invalid"
    )
    return 1


def _init_cache_if_enabled(primary_database: Path) -> None:
    """Initialize the sibling cache database when caching is enabled."""

    try:
        settings = Settings()
        if not settings.cache_enabled:
            print("Cache DB: skipped (POLYWEB_CACHE_ENABLED=false)")
            return
        cache_path = resolve_cache_database_path(
            primary_database, explicit_cache_database=settings.cache_db
        )
        if cache_path is None:
            print("Cache DB: skipped (in-memory or non-file database)")
            return
        print(f"Cache DB: {ensure_cache_database(cache_path)}")
    except (ValueError, OSError, sqlite3.Error) as error:
        raise DatabaseMigrationError(f"Cache DB initialization failed: {error}") from error


def _upgrade(database: Path) -> int:
    try:
        result = upgrade_database(database, auto_upgrade=True)
    except DatabaseResetRequired as error:
        print(str(error), file=sys.stderr)
        return 1
    print(f"Database: {result.database}")
    print(f"Revision: {result.current_revision}")
    if result.previous_revision is None and result.changed:
        print("Schema: created")
    elif result.changed:
        print(f"Schema: upgraded ({result.previous_revision} -> {result.current_revision})")
    else:
        print("Schema: already current")
    _init_cache_if_enabled(result.database)
    return 0


def _backup(database: Path, out_dir: Path, key_file: Path | None) -> int:
    checkpoint = backup_database_with_key(database, out_dir, encryption_key_file=key_file)
    print(f"Backup: {out_dir}")
    print(f"Revision: {checkpoint.alembic_revision}")
    print(f"Database SHA-256: {checkpoint.database_sha256}")
    if checkpoint.key_sha256 is not None:
        print(f"Key SHA-256: {checkpoint.key_sha256}")
    return 0


def _verify_backup(backup_dir: Path) -> int:
    checkpoint = verify_backup_checkpoint(backup_dir)
    print(f"Backup verified: {backup_dir}")
    print(f"Revision: {checkpoint.alembic_revision}")
    print(f"Database SHA-256: {checkpoint.database_sha256}")
    return 0


def _restore(database: Path, backup_dir: Path, key_file: Path | None) -> int:
    checkpoint = restore_database_with_key(backup_dir, database, encryption_key_file=key_file)
    print(f"Restored: {database}")
    print(f"Revision: {checkpoint.alembic_revision}")
    return 0


def _rehearse(database: Path) -> int:
    with tempfile.TemporaryDirectory(prefix="polyweb-rehearse-") as tmp_dir:
        result = rehearse_database_upgrade(database, Path(tmp_dir))
    print(f"Rehearsal passed: {result.previous_revision} -> {result.current_revision}")
    return 0


def _run(arguments: list[str] | None = None) -> int:
    options = _parser().parse_args(arguments)
    database = _selected_database(options.database)
    try:
        if options.command == "status":
            return _status(database)
        if options.command == "upgrade":
            return _upgrade(database)
        if options.command == "backup":
            return _backup(database, options.out, options.key_file)
        if options.command == "verify-backup":
            return _verify_backup(options.dir)
        if options.command == "restore":
            return _restore(database, options.dir, options.key_file)
        return _rehearse(database)
    except DatabaseMigrationError as error:
        print(str(error), file=sys.stderr)
        return 1


def main() -> None:
    """Run the database command and return its status to the shell."""

    raise SystemExit(_run())


if __name__ == "__main__":
    main()
