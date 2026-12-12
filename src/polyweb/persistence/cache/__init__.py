"""Sibling SQLite WAL persistence package for Polyweb's tiered cache."""

from polyweb.persistence.cache.factory import open_sqlite_cache_store
from polyweb.persistence.cache.protocols import (
    ExactDocumentCacheStore,
    ExactPutResult,
    SemanticCacheStore,
)
from polyweb.persistence.cache.sqlite_schema import CACHE_SCHEMA_VERSION, ensure_cache_database
from polyweb.persistence.cache.sqlite_store import SQLiteCacheStore

__all__ = [
    "CACHE_SCHEMA_VERSION",
    "ExactDocumentCacheStore",
    "ExactPutResult",
    "SQLiteCacheStore",
    "SemanticCacheStore",
    "ensure_cache_database",
    "open_sqlite_cache_store",
]
