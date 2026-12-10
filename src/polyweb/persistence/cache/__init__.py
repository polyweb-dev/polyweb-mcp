"""Pluggable cache persistence layer (SQLite WAL L1/L3/BM25 + vector protocol)."""

from polyweb.persistence.cache.factory import open_sqlite_cache_bundle
from polyweb.persistence.cache.protocols import CacheStoreBundle, SemanticCacheStore
from polyweb.persistence.cache.sqlite_schema import ensure_cache_database
from polyweb.persistence.cache.sqlite_store import SQLiteCacheStore

__all__ = [
    "CacheStoreBundle",
    "SQLiteCacheStore",
    "SemanticCacheStore",
    "ensure_cache_database",
    "open_sqlite_cache_bundle",
]
