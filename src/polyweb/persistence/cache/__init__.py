"""Sibling SQLite WAL persistence package for Polyweb's tiered cache."""

from polyweb.persistence.cache.sqlite_schema import CACHE_SCHEMA_VERSION, ensure_cache_database

from .factory import open_sqlite_cache_store
from .protocols import (
    CacheMetricsStore,
    ExactDocumentCacheStore,
    ExactPutResult,
    SemanticCacheStore,
)
from .sqlite_metrics import SQLiteCacheMetrics
from .sqlite_store import SQLiteCacheStore

__all__ = [
    "CACHE_SCHEMA_VERSION",
    "CacheMetricsStore",
    "ExactDocumentCacheStore",
    "ExactPutResult",
    "SQLiteCacheMetrics",
    "SQLiteCacheStore",
    "SemanticCacheStore",
    "ensure_cache_database",
    "open_sqlite_cache_store",
]
