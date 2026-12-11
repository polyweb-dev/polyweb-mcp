"""SQLite schema, compression helpers, and initialization for ``polyweb-cache.db``.

The cache database is intentionally separate from ``polyweb.db`` so cache
writes never contend with auth, vault, or strict budget reservations. It uses
WAL mode, zlib payload compression (zero extra core dependencies), and SQLite's
built-in FTS5 virtual table for zero-dependency BM25 lexical search.
"""

from __future__ import annotations

import sqlite3
import zlib
from contextlib import closing
from pathlib import Path
from typing import Final

CACHE_SCHEMA_VERSION: Final[int] = 1
_ZLIB_MAGIC: Final[bytes] = b"PWZ1"

_SCHEMA_STATEMENTS: Final[tuple[str, ...]] = (
    """
    CREATE TABLE IF NOT EXISTS cache_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS exact_search_cache (
        cache_key TEXT PRIMARY KEY,
        scope TEXT NOT NULL,
        project_id TEXT NOT NULL,
        account_id TEXT NOT NULL,
        operation TEXT NOT NULL,
        provider TEXT NOT NULL,
        normalized_query TEXT NOT NULL,
        raw_query TEXT NOT NULL,
        context_hash TEXT NOT NULL,
        cached_limit INTEGER NOT NULL,
        payload_blob BLOB NOT NULL,
        payload_bytes INTEGER NOT NULL,
        category TEXT NOT NULL DEFAULT 'semi_static',
        sub_category TEXT,
        pinned INTEGER NOT NULL DEFAULT 0,
        created_at INTEGER NOT NULL,
        expires_at INTEGER NOT NULL,
        last_accessed_at INTEGER NOT NULL,
        hit_count INTEGER NOT NULL DEFAULT 0,
        estimated_unit_cost_usd TEXT NOT NULL DEFAULT '0'
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_exact_scope_exp ON exact_search_cache(scope, expires_at)",
    (
        "CREATE INDEX IF NOT EXISTS idx_exact_project_cat "
        "ON exact_search_cache(project_id, category, pinned)"
    ),
    (
        "CREATE INDEX IF NOT EXISTS idx_exact_account_cat "
        "ON exact_search_cache(account_id, category, pinned)"
    ),
    (
        "CREATE INDEX IF NOT EXISTS idx_exact_context "
        "ON exact_search_cache(context_hash, scope, expires_at)"
    ),
    (
        "CREATE INDEX IF NOT EXISTS idx_exact_evict "
        "ON exact_search_cache(pinned, hit_count, last_accessed_at)"
    ),
    "CREATE INDEX IF NOT EXISTS idx_exact_expires ON exact_search_cache(expires_at)",
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS exact_search_fts USING fts5(
        cache_key UNINDEXED,
        scope UNINDEXED,
        context_hash UNINDEXED,
        normalized_query,
        tokenize = 'porter unicode61'
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS document_fetch_cache (
        cache_key TEXT PRIMARY KEY,
        scope TEXT NOT NULL,
        project_id TEXT NOT NULL,
        account_id TEXT NOT NULL,
        provider TEXT NOT NULL,
        canonical_url TEXT NOT NULL,
        extraction_profile_hash TEXT NOT NULL,
        max_chars INTEGER,
        payload_blob BLOB NOT NULL,
        payload_bytes INTEGER NOT NULL,
        etag TEXT,
        category TEXT NOT NULL DEFAULT 'semi_static',
        sub_category TEXT,
        pinned INTEGER NOT NULL DEFAULT 0,
        created_at INTEGER NOT NULL,
        expires_at INTEGER NOT NULL,
        last_accessed_at INTEGER NOT NULL,
        hit_count INTEGER NOT NULL DEFAULT 0,
        estimated_unit_cost_usd TEXT NOT NULL DEFAULT '0'
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_doc_scope_exp ON document_fetch_cache(scope, expires_at)",
    (
        "CREATE INDEX IF NOT EXISTS idx_doc_project_cat "
        "ON document_fetch_cache(project_id, category, pinned)"
    ),
    "CREATE INDEX IF NOT EXISTS idx_doc_url ON document_fetch_cache(canonical_url)",
    (
        "CREATE INDEX IF NOT EXISTS idx_doc_evict "
        "ON document_fetch_cache(pinned, hit_count, last_accessed_at)"
    ),
    "CREATE INDEX IF NOT EXISTS idx_doc_expires ON document_fetch_cache(expires_at)",
    """
    CREATE TABLE IF NOT EXISTS semantic_vectors (
        entry_id TEXT PRIMARY KEY,
        exact_key TEXT NOT NULL,
        scope TEXT NOT NULL,
        context_hash TEXT NOT NULL,
        embedding_fingerprint TEXT NOT NULL,
        normalized_query TEXT NOT NULL,
        raw_query TEXT NOT NULL,
        category TEXT NOT NULL DEFAULT 'semi_static',
        pinned INTEGER NOT NULL DEFAULT 0,
        created_at INTEGER NOT NULL DEFAULT 0,
        expires_at INTEGER NOT NULL,
        dimensions INTEGER NOT NULL,
        vector_f32 BLOB NOT NULL
    )
    """,
    (
        "CREATE INDEX IF NOT EXISTS idx_semvec_lookup "
        "ON semantic_vectors(scope, context_hash, embedding_fingerprint, expires_at)"
    ),
    "CREATE INDEX IF NOT EXISTS idx_semvec_exact ON semantic_vectors(exact_key)",
    "CREATE INDEX IF NOT EXISTS idx_semvec_expires ON semantic_vectors(expires_at)",
    """
    CREATE TABLE IF NOT EXISTS cache_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        project_id TEXT NOT NULL,
        account_id TEXT NOT NULL,
        operation TEXT NOT NULL,
        provider TEXT,
        tier TEXT NOT NULL,
        hit INTEGER NOT NULL,
        bypass_reason TEXT,
        category TEXT,
        lookup_ms REAL NOT NULL,
        model_inference_ms REAL NOT NULL DEFAULT 0.0,
        upstream_ms REAL,
        estimated_savings_usd TEXT NOT NULL DEFAULT '0',
        query_preview TEXT,
        observed_at INTEGER NOT NULL
    )
    """,
    (
        "CREATE INDEX IF NOT EXISTS idx_cache_events_proj_time "
        "ON cache_events(project_id, observed_at)"
    ),
    (
        "CREATE INDEX IF NOT EXISTS idx_cache_events_acct_time "
        "ON cache_events(account_id, observed_at)"
    ),
    "CREATE INDEX IF NOT EXISTS idx_cache_events_observed ON cache_events(observed_at)",
)


def compress_payload(payload_json: str) -> bytes:
    """Compress UTF-8 JSON with zlib (fast level 3) prefixed with magic bytes."""

    raw = payload_json.encode("utf-8")
    return _ZLIB_MAGIC + zlib.compress(raw, level=3)


def decompress_payload(blob: bytes) -> str:
    """Decompress a stored payload blob back into UTF-8 JSON."""

    if blob.startswith(_ZLIB_MAGIC):
        return zlib.decompress(blob[len(_ZLIB_MAGIC) :]).decode("utf-8")
    return blob.decode("utf-8")


def init_cache_schema_on_connection(conn: sqlite3.Connection) -> None:
    """Apply WAL pragmas and idempotent DDL to an open cache SQLite connection."""

    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA temp_store = MEMORY")
    for statement in _SCHEMA_STATEMENTS:
        conn.execute(statement)
    conn.execute(
        "INSERT OR REPLACE INTO cache_meta (key, value) VALUES ('schema_version', ?)",
        (str(CACHE_SCHEMA_VERSION),),
    )


def ensure_cache_database(database_path: Path) -> Path:
    """Create or upgrade ``polyweb-cache.db`` idempotently and return its path."""

    if str(database_path) == ":memory:":
        raise ValueError("polyweb-cache.db requires a filesystem path (cannot use ':memory:')")
    database_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(database_path, timeout=30.0)) as conn:
        init_cache_schema_on_connection(conn)
        conn.commit()
    return database_path


__all__ = [
    "CACHE_SCHEMA_VERSION",
    "compress_payload",
    "decompress_payload",
    "ensure_cache_database",
    "init_cache_schema_on_connection",
]
