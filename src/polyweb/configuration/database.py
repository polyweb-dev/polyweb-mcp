"""Location of the Polyweb SQLite database.

Persistence, the database CLIs, services, and transports share one precedence
rule for the database path. ``polyweb.services.monitoring`` re-exports these
names for existing callers.
"""

import os
from pathlib import Path
from typing import TypeGuard

DEFAULT_DB_FILENAME: str = "polyweb.db"
DB_ENV_VAR: str = "POLYWEB_DB"
DEFAULT_CACHE_DB_FILENAME: str = "polyweb-cache.db"
CACHE_DB_ENV_VAR: str = "POLYWEB_CACHE_DB"


def _environment_file_value(name: str) -> str | None:
    """Return one entry from the local ``.env`` file, or ``None``.

    The file is parsed directly instead of through the settings loader so this
    resolver stays cheap to import from persistence and the database CLIs, and
    so a missing file is not an error.
    """

    try:
        lines = Path(".env").read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in lines:
        key, separator, value = line.partition("=")
        if separator and key.strip() == name:
            return value.strip().strip('"').strip("'") or None
    return None


def resolve_database_path(database: str | Path | None = None) -> Path:
    """Return the telemetry database path.

    Precedence: the process ``POLYWEB_DB`` variable, an explicit argument, the
    local environment file, then the filename default. Process environment wins
    over the file so a worktree can override its own ``.env`` entry.
    """

    from_environment = os.environ.get(DB_ENV_VAR)
    if from_environment:
        return Path(from_environment)
    if database is not None:
        return Path(database)
    from_file = _environment_file_value(DB_ENV_VAR)
    if from_file:
        return Path(from_file)
    return Path(DEFAULT_DB_FILENAME)


_INVALID_PATH_SUFFIXES: tuple[str, ...] = ("/", "\\", "/.", "\\.", "/..", "\\..")


def is_memory_database_spec(text: str) -> bool:
    """Return whether a stripped SQLite target names an in-memory database."""
    lowered = text.lower()
    return "\x00" not in text and (
        lowered == ":memory:"
        or (lowered.startswith("file:") and (":memory:" in lowered or "mode=memory" in lowered))
    )


def _is_rejected_path_text(stripped: str) -> bool:
    lowered = stripped.lower()
    return (
        lowered == ":memory:"
        or lowered.startswith("file:")
        or lowered.endswith(("-wal", "-shm"))
        or stripped in {".", "..", "~"}
        or stripped.endswith(_INVALID_PATH_SUFFIXES)
    )


def normalize_real_database_path(candidate: object) -> Path | None:
    """Validate and normalize a filesystem SQLite DB path, or return ``None``."""
    if not issubclass(type(candidate), (str, Path)):
        return None
    raw = str(candidate)
    stripped = raw.strip()
    if not stripped or "\x00" in raw or _is_rejected_path_text(stripped):
        return None
    return Path(stripped).expanduser()


def is_real_database_path(candidate: object) -> TypeGuard[str | Path]:
    """Return whether ``candidate`` is a real filesystem SQLite database path."""
    return normalize_real_database_path(candidate) is not None


def resolve_cache_database_path(
    primary_database: object = None, *, explicit_cache_database: object = None
) -> Path | None:
    """Return the sibling cache DB path, or ``None`` for memory/invalid targets."""
    primary = (
        normalize_real_database_path(primary_database) if primary_database is not None else None
    )
    if primary_database is not None and primary is None:
        return None
    if explicit_cache_database is not None:
        return normalize_real_database_path(explicit_cache_database)
    configured = os.environ.get(CACHE_DB_ENV_VAR, "").strip() or _environment_file_value(
        CACHE_DB_ENV_VAR
    )
    if configured is not None:
        return normalize_real_database_path(configured)
    if primary is not None:
        return primary.with_name(f"{primary.stem}-cache.db")
    return Path(DEFAULT_CACHE_DB_FILENAME)


__all__ = [
    "CACHE_DB_ENV_VAR",
    "DB_ENV_VAR",
    "DEFAULT_CACHE_DB_FILENAME",
    "DEFAULT_DB_FILENAME",
    "is_memory_database_spec",
    "is_real_database_path",
    "normalize_real_database_path",
    "resolve_cache_database_path",
    "resolve_database_path",
]
