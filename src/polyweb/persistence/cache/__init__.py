"""Pluggable cache persistence layer (SQLite WAL L1/L3/BM25 + vector protocols)."""

from polyweb.persistence.cache.factory import open_sqlite_cache_bundle
from polyweb.persistence.cache.protocols import (
    CacheMetricsStore,
    CacheStoreBundle,
    DocumentCacheStore,
    ExactCacheStore,
    SemanticCacheStore,
    SparseSearchStore,
)
from polyweb.persistence.cache.sqlite_schema import ensure_cache_database
from polyweb.persistence.cache.sqlite_store import SQLiteCacheStore

__all__ = [
    "CacheMetricsStore",
    "CacheStoreBundle",
    "DocumentCacheStore",
    "ExactCacheStore",
    "SQLiteCacheStore",
    "SemanticCacheStore",
    "SparseSearchStore",
    "ensure_cache_database",
    "open_sqlite_cache_bundle",
]
