"""Sibling SQLite WAL persistence package for Polyweb's tiered cache."""

from polyweb.persistence.cache.sqlite_schema import CACHE_SCHEMA_VERSION, ensure_cache_database

from .factory import open_sqlite_cache_store
from .protocols import (
    CacheMaintenanceStore,
    CacheMetricsStore,
    ExactDocumentCacheStore,
    ExactPutResult,
    SemanticCacheStore,
)
from .qdrant_store import QdrantVectorCacheStore
from .sqlite_maintenance import SQLiteCacheMaintenance
from .sqlite_metrics import SQLiteCacheMetrics, scope_predicate, storage_scope_predicate
from .sqlite_store import SQLiteCacheStore
from .sqlite_vec_store import SQLiteVectorCacheStore

__all__ = [
    "CACHE_SCHEMA_VERSION",
    "CacheMaintenanceStore",
    "CacheMetricsStore",
    "ExactDocumentCacheStore",
    "ExactPutResult",
    "QdrantVectorCacheStore",
    "SQLiteCacheMaintenance",
    "SQLiteCacheMetrics",
    "SQLiteCacheStore",
    "SQLiteVectorCacheStore",
    "SemanticCacheStore",
    "ensure_cache_database",
    "open_sqlite_cache_store",
    "scope_predicate",
    "storage_scope_predicate",
]
