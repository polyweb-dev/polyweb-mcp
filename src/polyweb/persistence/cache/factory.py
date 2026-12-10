"""Factory composing the active pluggable cache store bundle."""

from __future__ import annotations

from pathlib import Path

from polyweb.persistence.cache.protocols import CacheStoreBundle, SemanticCacheStore
from polyweb.persistence.cache.sqlite_store import SQLiteCacheStore


def open_sqlite_cache_bundle(
    database_path: Path,
    *,
    semantic_store: SemanticCacheStore | None = None,
) -> CacheStoreBundle:
    """Open the dedicated ``polyweb-cache.db`` store and wrap it in a bundle."""

    store = SQLiteCacheStore(database_path)
    return CacheStoreBundle(
        exact=store,
        documents=store,
        sparse=store,
        metrics=store,
        semantic=semantic_store,
    )


__all__ = ["open_sqlite_cache_bundle"]
