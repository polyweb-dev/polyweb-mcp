"""SQLite WAL schema and initialization for sibling ``polyweb-cache.db``.

Keeps cache writes off ``polyweb.db``'s serialized auth/vault/budget writes.
``exact_search_cache`` and ``semantic_vectors`` include monotonic ``entry_version``
columns so CAS operations never collide within the same integer second.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Final

from polyweb.configuration.database import is_real_database_path

CACHE_SCHEMA_VERSION: Final[int] = 1

_TABLE_STATEMENTS: Final[tuple[str, ...]] = (
    """CREATE TABLE IF NOT EXISTS cache_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS exact_search_cache (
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
        entry_version INTEGER NOT NULL DEFAULT 1,
        created_at INTEGER NOT NULL,
        expires_at INTEGER NOT NULL,
        last_accessed_at INTEGER NOT NULL,
        hit_count INTEGER NOT NULL DEFAULT 0,
        estimated_unit_cost_usd TEXT NOT NULL DEFAULT '0'
    )""",
    """CREATE VIRTUAL TABLE IF NOT EXISTS exact_search_fts USING fts5(
        cache_key UNINDEXED,
        scope UNINDEXED,
        context_hash UNINDEXED,
        normalized_query,
        tokenize = 'porter unicode61'
    )""",
    """CREATE TABLE IF NOT EXISTS document_fetch_cache (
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
    )""",
    """CREATE TABLE IF NOT EXISTS semantic_vectors (
        entry_id TEXT PRIMARY KEY,
        exact_key TEXT NOT NULL,
        scope TEXT NOT NULL,
        context_hash TEXT NOT NULL,
        embedding_fingerprint TEXT NOT NULL,
        normalized_query TEXT NOT NULL,
        raw_query TEXT NOT NULL,
        category TEXT NOT NULL DEFAULT 'semi_static',
        pinned INTEGER NOT NULL DEFAULT 0,
        entry_version INTEGER NOT NULL DEFAULT 1,
        created_at INTEGER NOT NULL DEFAULT 0,
        expires_at INTEGER NOT NULL,
        dimensions INTEGER NOT NULL,
        vector_f32 BLOB NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS cache_events (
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
    )""",
)

_INDEX_SPECS: Final[tuple[tuple[str, str, str], ...]] = (
    ("idx_exact_scope_exp", "exact_search_cache", "scope, expires_at"),
    ("idx_exact_project_cat", "exact_search_cache", "project_id, category, pinned"),
    ("idx_exact_account_cat", "exact_search_cache", "account_id, category, pinned"),
    ("idx_exact_context", "exact_search_cache", "context_hash, scope, expires_at"),
    ("idx_exact_evict", "exact_search_cache", "pinned, hit_count, last_accessed_at"),
    ("idx_exact_expires", "exact_search_cache", "expires_at"),
    ("idx_doc_scope_exp", "document_fetch_cache", "scope, expires_at"),
    ("idx_doc_project_cat", "document_fetch_cache", "project_id, category, pinned"),
    ("idx_doc_url", "document_fetch_cache", "canonical_url"),
    ("idx_doc_evict", "document_fetch_cache", "pinned, hit_count, last_accessed_at"),
    ("idx_doc_expires", "document_fetch_cache", "expires_at"),
    (
        "idx_semvec_lookup",
        "semantic_vectors",
        "scope, context_hash, embedding_fingerprint, expires_at",
    ),
    ("idx_semvec_exact", "semantic_vectors", "exact_key"),
    ("idx_semvec_expires", "semantic_vectors", "expires_at"),
    ("idx_cache_events_proj_time", "cache_events", "project_id, observed_at"),
    ("idx_cache_events_acct_time", "cache_events", "account_id, observed_at"),
    ("idx_cache_events_observed", "cache_events", "observed_at"),
)


def _record_schema_version(conn: sqlite3.Connection) -> None:
    row = conn.execute("SELECT value FROM cache_meta WHERE key = 'schema_version'").fetchone()
    if row is not None:
        try:
            stored = int(row[0])
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid cache schema_version value: {row[0]!r}") from exc
        if stored > CACHE_SCHEMA_VERSION:
            raise ValueError(
                f"Cache schema version {stored} is newer than supported "
                f"version {CACHE_SCHEMA_VERSION}"
            )
    conn.execute(
        "INSERT OR REPLACE INTO cache_meta (key, value) VALUES ('schema_version', ?)",
        (str(CACHE_SCHEMA_VERSION),),
    )


def _init_cache_schema_on_connection(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA temp_store = MEMORY")
    for statement in _TABLE_STATEMENTS:
        conn.execute(statement)
    for index_name, table_name, columns in _INDEX_SPECS:
        conn.execute(f"CREATE INDEX IF NOT EXISTS {index_name} ON {table_name}({columns})")
    _record_schema_version(conn)


def ensure_cache_database(database_path: Path) -> Path:
    """Create or verify ``polyweb-cache.db`` idempotently and return its path."""

    if not is_real_database_path(database_path):
        raise ValueError(
            f"polyweb-cache.db requires a valid filesystem path, got {database_path!r}"
        )
    resolved = Path(database_path)
    if resolved.exists() and resolved.is_dir():
        raise ValueError(f"polyweb-cache.db path must be a file, not a directory: {resolved}")
    resolved.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(resolved, timeout=30.0)) as conn:
        _init_cache_schema_on_connection(conn)
        conn.commit()
    return resolved


__all__ = ["CACHE_SCHEMA_VERSION", "ensure_cache_database"]
