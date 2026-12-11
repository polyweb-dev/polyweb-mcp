"""Dedicated SQLite WAL store for L1 exact search, L3 URL fetch, FTS5 BM25, and metrics.

Uses :class:`~polyweb.persistence.sqlite_fast.SQLiteFastExecutor` on its own
``polyweb-cache.db`` file so cache reads execute in <1 ms and cache writes
never lock ``polyweb.db``.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

from polyweb.models.cache import (
    CacheBackendKind,
    CacheCleanupResult,
    CacheEntrySummary,
    CacheEventRecord,
    CacheMetricsSnapshot,
    CacheRetrievalMode,
    CacheVolatilityTier,
    DocumentCacheEntry,
    ExactCacheEntry,
    SparseMatch,
)
from polyweb.persistence.cache.sqlite_metrics import (
    collect_metrics_sync,
    insert_cache_event_sync,
    insert_cache_events_batch_sync,
    list_entries_sync,
    sweep_cache_sync,
)
from polyweb.persistence.cache.sqlite_schema import (
    compress_payload,
    decompress_payload,
    ensure_cache_database,
)
from polyweb.persistence.sqlite_fast import SQLiteFastExecutor

_FTS_TOKEN_RE = re.compile(r"[A-Za-z0-9]+")
_SQLITE_IN_CHUNK = 500


def _chunks(items: Sequence[str], size: int = _SQLITE_IN_CHUNK) -> Iterator[Sequence[str]]:
    for idx in range(0, len(items), size):
        yield items[idx : idx + size]


def _escape_like_prefix(prefix: str) -> str:
    return prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _category(raw: str | None) -> CacheVolatilityTier:
    try:
        return CacheVolatilityTier(raw or "")
    except ValueError:
        return CacheVolatilityTier.SEMI_STATIC


def _row_to_exact(row: sqlite3.Row) -> ExactCacheEntry:
    return ExactCacheEntry(
        cache_key=str(row["cache_key"]),
        scope=str(row["scope"]),
        project_id=UUID(str(row["project_id"])),
        account_id=UUID(str(row["account_id"])),
        operation=str(row["operation"]),
        provider=str(row["provider"]),
        normalized_query=str(row["normalized_query"]),
        raw_query=str(row["raw_query"]),
        context_hash=str(row["context_hash"]),
        cached_limit=int(row["cached_limit"]),
        payload_json=decompress_payload(bytes(row["payload_blob"])),
        payload_bytes=int(row["payload_bytes"]),
        category=_category(row["category"]),
        sub_category=row["sub_category"],
        pinned=bool(row["pinned"]),
        created_at=datetime.fromtimestamp(int(row["created_at"]), tz=UTC),
        expires_at=datetime.fromtimestamp(int(row["expires_at"]), tz=UTC),
        last_accessed_at=datetime.fromtimestamp(int(row["last_accessed_at"]), tz=UTC),
        hit_count=int(row["hit_count"]),
        estimated_unit_cost_usd=Decimal(str(row["estimated_unit_cost_usd"] or "0")),
    )


def _row_to_document(row: sqlite3.Row) -> DocumentCacheEntry:
    return DocumentCacheEntry(
        cache_key=str(row["cache_key"]),
        scope=str(row["scope"]),
        project_id=UUID(str(row["project_id"])),
        account_id=UUID(str(row["account_id"])),
        provider=str(row["provider"]),
        canonical_url=str(row["canonical_url"]),
        extraction_profile_hash=str(row["extraction_profile_hash"]),
        max_chars=row["max_chars"],
        payload_json=decompress_payload(bytes(row["payload_blob"])),
        payload_bytes=int(row["payload_bytes"]),
        etag=row["etag"],
        category=_category(row["category"]),
        sub_category=row["sub_category"],
        pinned=bool(row["pinned"]),
        created_at=datetime.fromtimestamp(int(row["created_at"]), tz=UTC),
        expires_at=datetime.fromtimestamp(int(row["expires_at"]), tz=UTC),
        last_accessed_at=datetime.fromtimestamp(int(row["last_accessed_at"]), tz=UTC),
        hit_count=int(row["hit_count"]),
        estimated_unit_cost_usd=Decimal(str(row["estimated_unit_cost_usd"] or "0")),
    )


def _fts_match_expression(query: str) -> str:
    """Turn a user query into a safe FTS5 MATCH expression (never syntax-errors)."""

    tokens = [tok.lower() for tok in _FTS_TOKEN_RE.findall(query) if len(tok) >= 2]
    if not tokens:
        return ""
    unique = list(dict.fromkeys(tokens[:16]))
    return " OR ".join(f'"{token}"' for token in unique)


def _purge_where(
    *,
    project_id: UUID | None,
    account_id: UUID | None,
    category: CacheVolatilityTier | None,
    url_prefix: str | None,
    include_pinned: bool,
    expired_only: bool,
    now: datetime | None,
) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if project_id is not None:
        clauses.append("project_id = ?")
        params.append(str(project_id))
    elif account_id is not None:
        clauses.append("account_id = ?")
        params.append(str(account_id))
    if category is not None:
        clauses.append("category = ?")
        params.append(category.value)
    if url_prefix:
        clauses.append("canonical_url LIKE ? ESCAPE '\\'")
        params.append(_escape_like_prefix(url_prefix))
    if not include_pinned:
        clauses.append("pinned = 0")
    if expired_only and now is not None:
        clauses.append("expires_at <= ?")
        params.append(int(now.timestamp()))
    return (" AND ".join(clauses) if clauses else "1 = 1"), params


class SQLiteCacheStore:
    """Dedicated ``polyweb-cache.db`` store for exact, document, BM25, and metrics."""

    def __init__(self, database_path: Path) -> None:
        if str(database_path) == ":memory:":
            raise ValueError("SQLiteCacheStore requires a filesystem path (cannot use ':memory:')")
        self._path = ensure_cache_database(database_path)
        self._executor = SQLiteFastExecutor(self._path)

    @property
    def database_path(self) -> Path:
        return self._path

    @property
    def executor(self) -> SQLiteFastExecutor:
        return self._executor

    async def aclose(self) -> None:
        self._executor.close()

    # -------------------------------------------------------------- exact L1

    async def get_exact(
        self,
        *,
        scopes: Sequence[str],
        cache_key_by_scope: dict[str, str],
        now: datetime,
    ) -> ExactCacheEntry | None:
        keys = [cache_key_by_scope[s] for s in scopes if s in cache_key_by_scope]
        if not keys:
            return None
        now_epoch = int(now.timestamp())

        def _read(conn: sqlite3.Connection) -> ExactCacheEntry | None:
            for key in keys:
                row = conn.execute(
                    "SELECT * FROM exact_search_cache WHERE cache_key = ? AND expires_at > ?",
                    (key, now_epoch),
                ).fetchone()
                if row is not None:
                    return _row_to_exact(row)
            return None

        return await self._executor.read(_read, priority=True)

    async def get_exact_by_key(
        self,
        *,
        cache_key: str,
        now: datetime,
    ) -> ExactCacheEntry | None:
        now_epoch = int(now.timestamp())

        def _read(conn: sqlite3.Connection) -> ExactCacheEntry | None:
            row = conn.execute(
                "SELECT * FROM exact_search_cache WHERE cache_key = ? AND expires_at > ?",
                (cache_key, now_epoch),
            ).fetchone()
            return None if row is None else _row_to_exact(row)

        return await self._executor.read(_read, priority=True)

    async def exact_entry_matches_version(
        self,
        *,
        cache_key: str,
        created_at_epoch: int,
    ) -> bool:
        """Return whether ``cache_key`` currently exists with the exact ``created_at``."""

        def _read(conn: sqlite3.Connection) -> bool:
            row = conn.execute(
                "SELECT 1 FROM exact_search_cache WHERE cache_key = ? AND created_at = ?",
                (cache_key, created_at_epoch),
            ).fetchone()
            return row is not None

        return await self._executor.read(_read)

    async def put_exact(self, entry: ExactCacheEntry, *, replace: bool = False) -> None:
        blob = compress_payload(entry.payload_json)
        pbytes = len(blob)

        def _write(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                INSERT INTO exact_search_cache (
                    cache_key, scope, project_id, account_id, operation, provider,
                    normalized_query, raw_query, context_hash,
                    cached_limit, payload_blob, payload_bytes, category, sub_category,
                    pinned, created_at, expires_at, last_accessed_at,
                    hit_count, estimated_unit_cost_usd
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    scope = excluded.scope,
                    project_id = excluded.project_id,
                    account_id = excluded.account_id,
                    operation = excluded.operation,
                    provider = excluded.provider,
                    normalized_query = excluded.normalized_query,
                    raw_query = excluded.raw_query,
                    context_hash = excluded.context_hash,
                    cached_limit = excluded.cached_limit,
                    payload_blob = excluded.payload_blob,
                    payload_bytes = excluded.payload_bytes,
                    category = excluded.category,
                    sub_category = excluded.sub_category,
                    pinned = MAX(exact_search_cache.pinned, excluded.pinned),
                    created_at = excluded.created_at,
                    expires_at = excluded.expires_at,
                    last_accessed_at = MAX(
                        exact_search_cache.last_accessed_at, excluded.last_accessed_at
                    ),
                    hit_count = exact_search_cache.hit_count,
                    estimated_unit_cost_usd = excluded.estimated_unit_cost_usd
                WHERE ? = 1
                   OR exact_search_cache.expires_at <= excluded.created_at
                   OR excluded.cached_limit >= exact_search_cache.cached_limit
                """,
                (
                    entry.cache_key,
                    entry.scope,
                    str(entry.project_id),
                    str(entry.account_id),
                    entry.operation,
                    entry.provider,
                    entry.normalized_query,
                    entry.raw_query,
                    entry.context_hash,
                    entry.cached_limit,
                    blob,
                    pbytes,
                    entry.category.value,
                    entry.sub_category,
                    1 if entry.pinned else 0,
                    int(entry.created_at.timestamp()),
                    int(entry.expires_at.timestamp()),
                    int(entry.last_accessed_at.timestamp()),
                    entry.hit_count,
                    str(entry.estimated_unit_cost_usd),
                    1 if replace else 0,
                ),
            )
            conn.execute("DELETE FROM exact_search_fts WHERE cache_key = ?", (entry.cache_key,))
            conn.execute(
                """
                INSERT INTO exact_search_fts (cache_key, scope, context_hash, normalized_query)
                VALUES (?, ?, ?, ?)
                """,
                (entry.cache_key, entry.scope, entry.context_hash, entry.normalized_query),
            )

        await self._executor.write_tx(_write)

    async def update_exact_classification(
        self,
        *,
        cache_key: str,
        category: CacheVolatilityTier,
        sub_category: str | None,
        expires_at: datetime,
        expected_created_at: datetime | None = None,
    ) -> bool:
        def _write(conn: sqlite3.Connection) -> bool:
            if expected_created_at is not None:
                cur = conn.execute(
                    """
                    UPDATE exact_search_cache
                    SET category = ?, sub_category = ?, expires_at = ?
                    WHERE cache_key = ? AND created_at = ?
                    """,
                    (
                        category.value,
                        sub_category,
                        int(expires_at.timestamp()),
                        cache_key,
                        int(expected_created_at.timestamp()),
                    ),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE exact_search_cache
                    SET category = ?, sub_category = ?, expires_at = ?
                    WHERE cache_key = ?
                    """,
                    (
                        category.value,
                        sub_category,
                        int(expires_at.timestamp()),
                        cache_key,
                    ),
                )
            if not cur.rowcount:
                return False
            if category is CacheVolatilityTier.REALTIME:
                conn.execute("DELETE FROM semantic_vectors WHERE exact_key = ?", (cache_key,))
            else:
                conn.execute(
                    """
                    UPDATE semantic_vectors
                    SET category = ?, expires_at = ?
                    WHERE exact_key = ?
                    """,
                    (category.value, int(expires_at.timestamp()), cache_key),
                )
            return True

        return await self._executor.write_tx(_write)

    async def delete_exact_if_version(
        self,
        *,
        cache_key: str,
        expected_created_at: datetime,
    ) -> bool:
        """Delete one exact entry + FTS/SQLite vectors only if ``created_at`` matches."""

        def _write(conn: sqlite3.Connection) -> bool:
            cur = conn.execute(
                "DELETE FROM exact_search_cache WHERE cache_key = ? AND created_at = ?",
                (cache_key, int(expected_created_at.timestamp())),
            )
            if not cur.rowcount:
                return False
            conn.execute("DELETE FROM exact_search_fts WHERE cache_key = ?", (cache_key,))
            conn.execute("DELETE FROM semantic_vectors WHERE exact_key = ?", (cache_key,))
            return True

        return await self._executor.write_tx(_write)

    async def touch_exact_batch(self, touches: Sequence[tuple[str, datetime, int]]) -> None:
        if not touches:
            return
        rows = [(delta, int(ts.timestamp()), key) for key, ts, delta in touches]

        def _write(conn: sqlite3.Connection) -> None:
            conn.executemany(
                """
                UPDATE exact_search_cache
                SET hit_count = hit_count + ?, last_accessed_at = MAX(last_accessed_at, ?)
                WHERE cache_key = ?
                """,
                rows,
            )

        await self._executor.write_tx(_write)

    async def purge_exact(
        self,
        *,
        project_id: UUID | None = None,
        account_id: UUID | None = None,
        category: CacheVolatilityTier | None = None,
        include_pinned: bool = False,
        expired_only: bool = False,
        now: datetime | None = None,
    ) -> tuple[int, int, list[str]]:
        where_sql, params = _purge_where(
            project_id=project_id,
            account_id=account_id,
            category=category,
            url_prefix=None,
            include_pinned=include_pinned,
            expired_only=expired_only,
            now=now,
        )

        def _write(conn: sqlite3.Connection) -> tuple[int, int, list[str]]:
            rows = conn.execute(
                f"SELECT cache_key, payload_bytes FROM exact_search_cache WHERE {where_sql}",
                params,
            ).fetchall()
            if not rows:
                return 0, 0, []
            keys = [str(r["cache_key"]) for r in rows]
            freed = sum(int(r["payload_bytes"]) for r in rows)
            conn.execute(f"DELETE FROM exact_search_cache WHERE {where_sql}", params)
            for chunk in _chunks(keys):
                placeholders = ",".join("?" for _ in chunk)
                conn.execute(
                    f"DELETE FROM exact_search_fts WHERE cache_key IN ({placeholders})", chunk
                )
                conn.execute(
                    f"DELETE FROM semantic_vectors WHERE exact_key IN ({placeholders})", chunk
                )
            return len(keys), freed, keys

        return await self._executor.write_tx(_write)

    # ------------------------------------------------------------ document L3

    async def get_document(
        self,
        *,
        scopes: Sequence[str],
        cache_key_by_scope: dict[str, str],
        now: datetime,
    ) -> DocumentCacheEntry | None:
        keys = [cache_key_by_scope[s] for s in scopes if s in cache_key_by_scope]
        if not keys:
            return None
        now_epoch = int(now.timestamp())

        def _read(conn: sqlite3.Connection) -> DocumentCacheEntry | None:
            for key in keys:
                row = conn.execute(
                    "SELECT * FROM document_fetch_cache WHERE cache_key = ? AND expires_at > ?",
                    (key, now_epoch),
                ).fetchone()
                if row is not None:
                    return _row_to_document(row)
            return None

        return await self._executor.read(_read, priority=True)

    async def put_document(self, entry: DocumentCacheEntry) -> None:
        blob = compress_payload(entry.payload_json)
        pbytes = len(blob)

        def _write(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                INSERT INTO document_fetch_cache (
                    cache_key, scope, project_id, account_id, provider, canonical_url,
                    extraction_profile_hash, max_chars, payload_blob, payload_bytes,
                    etag, category, sub_category, pinned, created_at,
                    expires_at, last_accessed_at, hit_count,
                    estimated_unit_cost_usd
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    scope = excluded.scope,
                    project_id = excluded.project_id,
                    account_id = excluded.account_id,
                    provider = excluded.provider,
                    canonical_url = excluded.canonical_url,
                    extraction_profile_hash = excluded.extraction_profile_hash,
                    max_chars = excluded.max_chars,
                    payload_blob = excluded.payload_blob,
                    payload_bytes = excluded.payload_bytes,
                    etag = excluded.etag,
                    category = excluded.category,
                    sub_category = excluded.sub_category,
                    pinned = MAX(document_fetch_cache.pinned, excluded.pinned),
                    created_at = excluded.created_at,
                    expires_at = excluded.expires_at,
                    last_accessed_at = MAX(
                        document_fetch_cache.last_accessed_at, excluded.last_accessed_at
                    ),
                    hit_count = document_fetch_cache.hit_count,
                    estimated_unit_cost_usd = excluded.estimated_unit_cost_usd
                """,
                (
                    entry.cache_key,
                    entry.scope,
                    str(entry.project_id),
                    str(entry.account_id),
                    entry.provider,
                    entry.canonical_url,
                    entry.extraction_profile_hash,
                    entry.max_chars,
                    blob,
                    pbytes,
                    entry.etag,
                    entry.category.value,
                    entry.sub_category,
                    1 if entry.pinned else 0,
                    int(entry.created_at.timestamp()),
                    int(entry.expires_at.timestamp()),
                    int(entry.last_accessed_at.timestamp()),
                    entry.hit_count,
                    str(entry.estimated_unit_cost_usd),
                ),
            )

        await self._executor.write_tx(_write)

    async def touch_document_batch(self, touches: Sequence[tuple[str, datetime, int]]) -> None:
        if not touches:
            return
        rows = [(delta, int(ts.timestamp()), key) for key, ts, delta in touches]

        def _write(conn: sqlite3.Connection) -> None:
            conn.executemany(
                """
                UPDATE document_fetch_cache
                SET hit_count = hit_count + ?, last_accessed_at = MAX(last_accessed_at, ?)
                WHERE cache_key = ?
                """,
                rows,
            )

        await self._executor.write_tx(_write)

    async def purge_documents(
        self,
        *,
        project_id: UUID | None = None,
        account_id: UUID | None = None,
        category: CacheVolatilityTier | None = None,
        url_prefix: str | None = None,
        include_pinned: bool = False,
        expired_only: bool = False,
        now: datetime | None = None,
    ) -> tuple[int, int]:
        where_sql, params = _purge_where(
            project_id=project_id,
            account_id=account_id,
            category=category,
            url_prefix=url_prefix,
            include_pinned=include_pinned,
            expired_only=expired_only,
            now=now,
        )

        def _write(conn: sqlite3.Connection) -> tuple[int, int]:
            row = conn.execute(
                f"SELECT COUNT(*) AS cnt, COALESCE(SUM(payload_bytes), 0) AS bytes "
                f"FROM document_fetch_cache WHERE {where_sql}",
                params,
            ).fetchone()
            count = int(row["cnt"]) if row else 0
            freed = int(row["bytes"]) if row else 0
            if count > 0:
                conn.execute(f"DELETE FROM document_fetch_cache WHERE {where_sql}", params)
            return count, freed

        return await self._executor.write_tx(_write)

    # ------------------------------------------------------------ FTS5 BM25

    async def search_bm25(
        self,
        *,
        scopes: Sequence[str],
        context_hash: str,
        query: str,
        now: datetime,
        limit: int = 5,
    ) -> list[SparseMatch]:
        expr = _fts_match_expression(query)
        if not expr or not scopes:
            return []
        now_epoch = int(now.timestamp())
        placeholders = ",".join("?" for _ in scopes)

        def _read(conn: sqlite3.Connection) -> list[SparseMatch]:
            rows = conn.execute(
                f"""
                SELECT e.cache_key, e.scope, e.normalized_query, e.raw_query,
                       e.category, bm25(exact_search_fts) AS rank_score
                FROM exact_search_fts f
                JOIN exact_search_cache e ON e.cache_key = f.cache_key
                WHERE exact_search_fts MATCH ?
                  AND e.scope IN ({placeholders})
                  AND e.context_hash = ?
                  AND e.category != 'realtime'
                  AND e.expires_at > ?
                ORDER BY rank_score ASC
                LIMIT ?
                """,
                (expr, *scopes, context_hash, now_epoch, max(1, min(limit, 20))),
            ).fetchall()
            # SQLite bm25() returns negative scores (closer to -inf is better).
            return [
                SparseMatch(
                    exact_key=str(r["cache_key"]),
                    scope=str(r["scope"]),
                    normalized_query=str(r["normalized_query"]),
                    raw_query=str(r["raw_query"]),
                    bm25_score=max(0.0, -float(r["rank_score"])),
                    category=_category(r["category"]),
                )
                for r in rows
            ]

        return await self._executor.read(_read)

    # --------------------------------------------------- metrics & governance

    async def record_event(self, event: CacheEventRecord) -> None:
        await self._executor.write_tx(lambda conn: insert_cache_event_sync(conn, event))

    async def record_events_batch(self, events: Sequence[CacheEventRecord]) -> None:
        if not events:
            return
        batch = list(events)
        await self._executor.write_tx(lambda conn: insert_cache_events_batch_sync(conn, batch))

    async def get_metrics(
        self,
        *,
        project_id: UUID | None,
        account_id: UUID,
        window_hours: int,
        max_cache_bytes: int,
        max_entries: int,
        active_backend: CacheBackendKind,
        active_retrieval_mode: CacheRetrievalMode,
        embedding_fingerprint: str | None,
        now: datetime,
    ) -> CacheMetricsSnapshot:
        return await self._executor.read(
            lambda conn: collect_metrics_sync(
                conn,
                project_id=project_id,
                account_id=account_id,
                window_hours=window_hours,
                max_cache_bytes=max_cache_bytes,
                max_entries=max_entries,
                active_backend=active_backend,
                active_retrieval_mode=active_retrieval_mode,
                embedding_fingerprint=embedding_fingerprint,
                now=now,
            )
        )

    async def list_entries(
        self,
        *,
        project_id: UUID | None,
        account_id: UUID,
        category: CacheVolatilityTier | None = None,
        kind: str | None = None,
        pinned_only: bool = False,
        limit: int = 50,
        now: datetime,
    ) -> list[CacheEntrySummary]:
        return await self._executor.read(
            lambda conn: list_entries_sync(
                conn,
                project_id=project_id,
                account_id=account_id,
                category=category,
                kind=kind,
                pinned_only=pinned_only,
                limit=limit,
                now=now,
            )
        )

    async def set_entry_pinned(
        self,
        *,
        entry_id: str,
        project_id: UUID | None,
        account_id: UUID,
        pinned: bool,
    ) -> bool:
        where_col, owner_val = _owner_predicate(project_id, account_id)
        flag = int(pinned)
        return await self._executor.write_tx(
            lambda conn: _set_entry_pinned_sync(conn, entry_id, where_col, owner_val, flag)
        )

    async def delete_entry(
        self,
        *,
        entry_id: str,
        project_id: UUID | None,
        account_id: UUID,
    ) -> bool:
        where_col, owner_val = _owner_predicate(project_id, account_id)

        def _write(conn: sqlite3.Connection) -> bool:
            c1 = conn.execute(
                f"DELETE FROM exact_search_cache WHERE cache_key = ? AND {where_col}",
                (entry_id, owner_val),
            )
            if c1.rowcount:
                conn.execute("DELETE FROM exact_search_fts WHERE cache_key = ?", (entry_id,))
                conn.execute("DELETE FROM semantic_vectors WHERE exact_key = ?", (entry_id,))
            c2 = conn.execute(
                f"DELETE FROM document_fetch_cache WHERE cache_key = ? AND {where_col}",
                (entry_id, owner_val),
            )
            return bool(c1.rowcount or c2.rowcount)

        return await self._executor.write_tx(_write)

    async def sweep(
        self,
        *,
        now: datetime,
        max_cache_bytes: int,
        max_entries: int,
        project_id: UUID | None = None,
        account_id: UUID | None = None,
        batch_size: int = 500,
    ) -> tuple[CacheCleanupResult, list[str]]:
        return await self._executor.write_tx(
            lambda conn: sweep_cache_sync(
                conn,
                now=now,
                max_cache_bytes=max_cache_bytes,
                max_entries=max_entries,
                project_id=project_id,
                account_id=account_id,
                batch_size=batch_size,
            )
        )


def _owner_predicate(project_id: UUID | None, account_id: UUID) -> tuple[str, str]:
    if project_id is not None:
        return "project_id = ?", str(project_id)
    return "account_id = ?", str(account_id)


def _set_entry_pinned_sync(
    conn: sqlite3.Connection,
    entry_id: str,
    where_col: str,
    owner_val: str,
    flag: int,
) -> bool:
    c1 = conn.execute(
        f"UPDATE exact_search_cache SET pinned = ? WHERE cache_key = ? AND {where_col}",
        (flag, entry_id, owner_val),
    )
    c2 = conn.execute(
        f"UPDATE document_fetch_cache SET pinned = ? WHERE cache_key = ? AND {where_col}",
        (flag, entry_id, owner_val),
    )
    if c1.rowcount:
        conn.execute(
            "UPDATE semantic_vectors SET pinned = ? WHERE exact_key = ?",
            (flag, entry_id),
        )
    return bool(c1.rowcount or c2.rowcount)


__all__ = ["SQLiteCacheStore"]
