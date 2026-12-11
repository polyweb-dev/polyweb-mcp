"""Location of the Polyweb SQLite database.

Persistence, the database CLIs, services, and transports share one precedence
rule for the database path. ``polyweb.services.monitoring`` re-exports these
names for existing callers.
"""

import os
from pathlib import Path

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


def resolve_cache_database_path(
    primary_database: str | Path | None = None,
    *,
    explicit_cache_database: str | Path | None = None,
) -> Path:
    """Return the companion cache SQLite database path.

    Precedence: explicit argument, process ``POLYWEB_CACHE_DB``, ``.env``
    ``POLYWEB_CACHE_DB``, then a sibling ``<stem>-cache.db`` beside the
    primary database (e.g. ``polyweb.db`` -> ``polyweb-cache.db``). Keeping
    the cache in a dedicated WAL database guarantees cache writes never
    contend with ``polyweb.db``'s serialized auth/vault/budget writes.
    """

    if explicit_cache_database is not None:
        return Path(explicit_cache_database)
    from_environment = os.environ.get(CACHE_DB_ENV_VAR)
    if from_environment:
        return Path(from_environment)
    from_file = _environment_file_value(CACHE_DB_ENV_VAR)
    if from_file:
        return Path(from_file)
    if primary_database is not None:
        primary = Path(primary_database)
        if str(primary) == ":memory:":
            return Path(":memory:")
        stem = primary.stem or "polyweb"
        return primary.with_name(f"{stem}-cache.db")
    return Path(DEFAULT_CACHE_DB_FILENAME)


__all__ = [
    "CACHE_DB_ENV_VAR",
    "DB_ENV_VAR",
    "DEFAULT_CACHE_DB_FILENAME",
    "DEFAULT_DB_FILENAME",
    "resolve_cache_database_path",
    "resolve_database_path",
]
