"""Location of the Polyweb SQLite database.

Persistence, the database CLIs, services, and transports share one precedence
rule for the database path. ``polyweb.services.monitoring`` re-exports these
names for existing callers.
"""

import os
from pathlib import Path

DEFAULT_DB_FILENAME: str = "polyweb.db"
DB_ENV_VAR: str = "POLYWEB_DB"


def _environment_file_value(name: str) -> str | None:
    """Return one entry from the local ``.env`` file, or ``None``.

    The file is parsed directly instead of through the settings loader so this
    resolver stays cheap to import from persistence and the database CLIs, and
    so a missing file is not an error.
    """

    path = Path(".env")
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if separator and key.strip() == name:
            stripped = value.strip().strip('"').strip("'")
            return stripped or None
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


__all__ = ["DB_ENV_VAR", "DEFAULT_DB_FILENAME", "resolve_database_path"]
