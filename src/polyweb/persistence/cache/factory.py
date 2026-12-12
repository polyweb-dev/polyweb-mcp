"""Safe factory for opening the dedicated ``polyweb-cache.db`` SQLite store."""

from __future__ import annotations

from polyweb.configuration.database import resolve_cache_database_path
from polyweb.persistence.cache.sqlite_store import SQLiteCacheStore


def open_sqlite_cache_store(
    primary_database: object = None, *, explicit_cache_database: object = None
) -> SQLiteCacheStore | None:
    """Open the sibling SQLite cache store, or return ``None`` for memory/mock paths."""
    path = resolve_cache_database_path(
        primary_database, explicit_cache_database=explicit_cache_database
    )
    return None if path is None else SQLiteCacheStore(path)


__all__ = ["open_sqlite_cache_store"]
