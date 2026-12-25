"""SQLite WAL schema and initialization for sibling ``polyweb-cache.db``."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Final
from urllib.parse import urlsplit

from polyweb.configuration.database import normalize_real_database_path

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
        origin TEXT NOT NULL DEFAULT 'local',
        pinned INTEGER NOT NULL DEFAULT 0,
        entry_version INTEGER NOT NULL DEFAULT 1 CHECK (entry_version >= 1),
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
        origin TEXT NOT NULL DEFAULT 'local',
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
        entry_version INTEGER NOT NULL DEFAULT 1 CHECK (entry_version >= 1),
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
        origin TEXT,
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


def _validate_existing_schema_version(conn: sqlite3.Connection) -> None:
    has_meta = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'cache_meta'"
    ).fetchone()
    if has_meta is None:
        return
    row = conn.execute("SELECT value FROM cache_meta WHERE key = 'schema_version'").fetchone()
    if row is None:
        return
    try:
        stored = int(row[0])
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid cache schema_version value: {row[0]!r}") from exc
    if stored < 1:
        raise ValueError(f"Invalid cache schema_version value: {row[0]!r}")
    if stored > CACHE_SCHEMA_VERSION:
        raise ValueError(
            f"Cache schema version {stored} is newer than supported version {CACHE_SCHEMA_VERSION}"
        )


_ORIGIN_COLUMN_SPECS: Final[tuple[tuple[str, str], ...]] = (
    ("exact_search_cache", "TEXT NOT NULL DEFAULT 'local'"),
    ("document_fetch_cache", "TEXT NOT NULL DEFAULT 'local'"),
    ("cache_events", "TEXT"),
)


def _ensure_origin_columns(conn: sqlite3.Connection) -> None:
    """Add additive ``origin`` columns idempotently to pre-existing v1 cache databases."""
    for table, col_def in _ORIGIN_COLUMN_SPECS:
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if "origin" not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN origin {col_def}")


def _init_cache_schema_on_connection(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA busy_timeout = 5000")
    _validate_existing_schema_version(conn)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA temp_store = MEMORY")
    for statement in _TABLE_STATEMENTS:
        conn.execute(statement)
    _ensure_origin_columns(conn)
    for index_name, table_name, columns in _INDEX_SPECS:
        conn.execute(f"CREATE INDEX IF NOT EXISTS {index_name} ON {table_name}({columns})")
    conn.execute(
        "INSERT OR REPLACE INTO cache_meta (key, value) VALUES ('schema_version', ?)",
        (str(CACHE_SCHEMA_VERSION),),
    )


def ensure_cache_database(database_path: Path | str) -> Path:
    """Create or verify ``polyweb-cache.db`` idempotently and return its path."""
    resolved = normalize_real_database_path(database_path)
    if resolved is None:
        raise ValueError(f"polyweb-cache.db requires a valid filesystem path: {database_path!r}")
    if resolved.exists() and resolved.is_dir():
        raise ValueError(f"polyweb-cache.db path must be a file, not a directory: {resolved}")
    resolved.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(resolved, timeout=30.0)) as conn:
        _init_cache_schema_on_connection(conn)
        conn.commit()
    return resolved


def safe_cache_entry_label(provider: str, kind: str, raw_label: str) -> str:
    """Redact ScrapeCreators query/URL labels down to safe host-only metadata."""

    if provider != "scrapecreators":
        return raw_label
    if kind == "fetch":
        host = (urlsplit(raw_label).hostname or "").strip().lower()
        return f"ScrapeCreators fetch ({host})" if host else "ScrapeCreators fetch (redacted)"
    return "ScrapeCreators search (redacted)"


__all__ = ["CACHE_SCHEMA_VERSION", "ensure_cache_database", "safe_cache_entry_label"]
