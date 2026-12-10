"""Factory composing the active cache store bundle."""

from __future__ import annotations

from pathlib import Path

from polyweb.persistence.cache.protocols import CacheStoreBundle, SemanticCacheStore
from polyweb.persistence.cache.sqlite_store import SQLiteCacheStore
from polyweb.persistence.cache.sqlite_vec_store import SQLiteVectorStore


def open_sqlite_cache_bundle(
    database_path: Path,
    *,
    semantic_store: SemanticCacheStore | None = None,
) -> CacheStoreBundle:
    """Open the dedicated ``polyweb-cache.db`` store and wrap it in a bundle."""

    store = SQLiteCacheStore(database_path)
    vec_store = semantic_store or SQLiteVectorStore(database_path, executor=store.executor)
    return CacheStoreBundle(store=store, semantic=vec_store)


__all__ = ["open_sqlite_cache_bundle"]
