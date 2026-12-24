"""Dedicated SQLite WAL entry inspection, pin/delete, and tenant-scoped LRU/expiry sweeper."""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, Final, Literal
from urllib.parse import urlsplit

from polyweb.models import cache as cm
from polyweb.persistence.cache.protocols import EntryFilterKind, EntryKind
from polyweb.persistence.cache.sqlite_metrics import scope_predicate
from polyweb.persistence.cache.sqlite_metrics import (
    storage_scope_predicate as storage_scope_predicate,
)
from polyweb.persistence.sqlite_fast import SQLiteFastExecutor

type _CanonKind = Literal["exact", "document"]
type _ListKind = Literal["exact", "document", "all"]
type _SqlPred = tuple[str, tuple[Any, ...]]
type _Flags = tuple[bool, bool, int]
type _Caps = tuple[int | None, int | None]

MAX_LIKE_PATTERN_BYTES: Final[int] = 4_096
_CHUNK_SIZE: Final[int] = 500
_MIN_I64, _MAX_I64 = -(1 << 63), (1 << 63) - 1
_MIN_EPOCH, _MAX_EPOCH = -62_135_596_800, 253_402_300_799
_EX_TBL, _DOC_TBL = "exact_search_cache", "document_fetch_cache"
_SAFE_BYTES: Final[str] = "MAX(0, CAST(payload_bytes AS INTEGER))"
_SAFE_HITS: Final[str] = "MAX(0, CAST(hit_count AS INTEGER))"
_KIND_MAP: Final[dict[str, _CanonKind]] = {
    "exact": "exact",
    "search": "exact",
    "document": "document",
    "fetch": "document",
}
_TABLES: Final[dict[_CanonKind, str]] = {"exact": _EX_TBL, "document": _DOC_TBL}
_EX_LIKE: Final[str] = r"(raw_query LIKE ? ESCAPE '\' OR normalized_query LIKE ? ESCAPE '\')"
_DOC_LIKE: Final[str] = r"canonical_url LIKE ? ESCAPE '\'"
_EX_EXTRA: Final[str] = "cached_limit, NULL AS max_chars"
_DOC_EXTRA: Final[str] = "NULL AS cached_limit, max_chars"
_LIST_SPECS: Final[tuple[tuple[_CanonKind, str, str, str, str, str], ...]] = (
    ("exact", "search", _EX_TBL, "raw_query", _EX_LIKE, _EX_EXTRA),
    ("document", "fetch", _DOC_TBL, "canonical_url", _DOC_LIKE, _DOC_EXTRA),
)


def _to_utc(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(UTC)
    if not isinstance(value, datetime):
        raise TypeError("now must be a timezone-aware datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    return value.astimezone(UTC)


def _utc_from_epoch(raw: Any) -> datetime:
    return datetime.fromtimestamp(max(_MIN_EPOCH, min(_MAX_EPOCH, int(raw))), tz=UTC)


def _category(raw: str | None) -> cm.CacheVolatilityTier:
    try:
        return cm.CacheVolatilityTier(raw or "")
    except ValueError:
        return cm.CacheVolatilityTier.SEMI_STATIC


def _origin(raw: str | None) -> cm.CacheOrigin:
    try:
        return cm.CacheOrigin(raw or "")
    except ValueError:
        return cm.CacheOrigin.LOCAL


def _require_bool(value: bool, name: str) -> bool:
    if not isinstance(value, bool):
        raise TypeError(f"{name} must be a bool")
    return value


def _require_int(value: int, name: str, *, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an integer")
    if value < minimum or value > _MAX_I64:
        raise ValueError(f"{name} must be between {minimum} and {_MAX_I64}")
    return value


def _canonical_kind(kind: str) -> _CanonKind:
    if not isinstance(kind, str):
        raise TypeError("kind must be a string")
    if (canonical := _KIND_MAP.get(kind)) is None:
        raise ValueError(f"kind must be one of {tuple(_KIND_MAP)}")
    return canonical


def _opt_positive_int(raw: object) -> int | None:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        return None
    return raw


def _target_entry(
    scope: str | None, kind: EntryKind, cache_key: str
) -> tuple[str, tuple[Any, ...], _CanonKind, str, str]:
    where, params = storage_scope_predicate(scope)
    entry_kind = _canonical_kind(kind)
    if not isinstance(cache_key, str):
        raise TypeError("cache_key must be a string")
    if not cache_key.strip():
        raise ValueError("cache_key must be a non-empty string")
    return where, params, entry_kind, _TABLES[entry_kind], cache_key


def _clean_like_pattern(query_filter: str | None) -> str | None:
    if query_filter is None:
        return None
    if not isinstance(query_filter, str):
        raise TypeError("query_filter must be a string or None")
    if "\x00" in query_filter:
        raise ValueError("query_filter must not contain NUL bytes")
    if not (cleaned := query_filter.strip().lower()):
        return None
    pat = f"%{cleaned.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')}%"
    if len(pat.encode("utf-8")) > MAX_LIKE_PATTERN_BYTES:
        raise ValueError(f"query_filter exceeds {MAX_LIKE_PATTERN_BYTES}-byte LIKE pattern limit")
    return pat


def _delete_key_chunks(conn: sqlite3.Connection, table: str, col: str, keys: Sequence[str]) -> int:
    removed = 0
    for start in range(0, len(keys), _CHUNK_SIZE):
        chunk = keys[start : start + _CHUNK_SIZE]
        ph = ",".join("?" for _ in chunk)
        removed += int(conn.execute(f"DELETE FROM {table} WHERE {col} IN ({ph})", chunk).rowcount)
    return removed


def delete_exact_sidecars(conn: sqlite3.Connection, keys: Sequence[str]) -> int:
    """Delete FTS5 and semantic_vectors rows for ``keys`` in <=500-key chunks."""
    _delete_key_chunks(conn, "exact_search_fts", "cache_key", keys)
    return _delete_key_chunks(conn, "semantic_vectors", "exact_key", keys)


def _build_list_queries(
    scope_pred: _SqlPred, kind: _ListKind, like_pat: str | None, flags: _Flags
) -> tuple[str, str, list[Any]]:
    where, scope_params = scope_pred
    pinned_only, include_expired, now_epoch = flags
    counts, selects, all_params = [], [], []
    cols = (
        "scope, provider, category, sub_category, origin, (pinned != 0) AS pinned, "
        f"{_SAFE_HITS} AS hit_count, {_SAFE_BYTES} AS payload_bytes, "
        "created_at, expires_at, last_accessed_at"
    )
    for filter_kind, summary_kind, table, label_col, like_sql, extra_cols in _LIST_SPECS:
        if kind not in ("all", filter_kind):
            continue
        clauses, params = [where], [*scope_params]
        if not include_expired:
            clauses.append("expires_at > ?")
            params.append(now_epoch)
        if pinned_only:
            clauses.append("pinned != 0")
        if like_pat is not None:
            clauses.append(f"provider != 'scrapecreators' AND {like_sql}")
            params.extend((like_pat,) * like_sql.count("?"))
        pred = " AND ".join(clauses)
        counts.append(f"(SELECT COUNT(*) FROM {table} WHERE {pred})")
        selects.append(
            f"SELECT cache_key AS entry_id, '{summary_kind}' AS kind, {label_col} AS label, "
            f"{cols}, {extra_cols} FROM {table} WHERE {pred}"
        )
        all_params.extend(params)
    order = "ORDER BY pinned DESC, last_accessed_at DESC, created_at DESC, entry_id ASC, kind ASC"
    cnt_q = f"SELECT {' + '.join(counts)}"
    pg_q = f"{' UNION ALL '.join(selects)} {order} LIMIT ? OFFSET ?"
    return cnt_q, pg_q, all_params


def _safe_entry_label(provider: str, kind: str, raw_label: str) -> str:
    if provider != "scrapecreators":
        return raw_label
    if kind == "fetch":
        host = (urlsplit(raw_label).hostname or "").strip().lower()
        return f"ScrapeCreators fetch ({host})" if host else "ScrapeCreators fetch (redacted)"
    return "ScrapeCreators search (redacted)"


def _row_to_summary(row: sqlite3.Row, now_utc: datetime) -> cm.CacheEntrySummary:
    ts = {c: _utc_from_epoch(row[c]) for c in ("created_at", "expires_at", "last_accessed_at")}
    provider, kind, raw_label = str(row["provider"]), str(row["kind"]), str(row["label"])
    ext = {
        "label": _safe_entry_label(provider, kind, raw_label),
        "category": _category(row["category"]),
        "origin": _origin(row["origin"]),
        "pinned": bool(row["pinned"]),
        "cached_limit": _opt_positive_int(row["cached_limit"]),
        "max_chars": _opt_positive_int(row["max_chars"]),
    }
    age = cm.compute_age_seconds(ts["created_at"], now_utc)
    return cm.CacheEntrySummary.model_validate({**dict(row), **ts, **ext, "age_seconds": age})


def _delete_expired(
    conn: sqlite3.Connection, scope_pred: _SqlPred, now_epoch: int
) -> tuple[int, int, int]:
    where, params = scope_pred
    pred, args = f"WHERE {where} AND pinned = 0 AND expires_at <= ?", (*params, now_epoch)
    ex_q = f"DELETE FROM {_EX_TBL} {pred} RETURNING cache_key, {_SAFE_BYTES}"
    doc_q = f"DELETE FROM {_DOC_TBL} {pred} RETURNING {_SAFE_BYTES}"
    ex_rows, doc_rows = conn.execute(ex_q, args).fetchall(), conn.execute(doc_q, args).fetchall()
    ex_keys = [str(r[0]) for r in ex_rows]
    freed = sum(int(r[1]) for r in ex_rows) + sum(int(r[0]) for r in doc_rows)
    return len(ex_keys) + len(doc_rows), delete_exact_sidecars(conn, ex_keys), freed


def _evict_to_limits(
    conn: sqlite3.Connection, scope_pred: _SqlPred, rem_e: int, rem_b: int, caps: _Caps
) -> tuple[int, int, int, int, int]:
    cap_e, cap_b = caps

    def _over(e: int, b: int) -> bool:
        return (cap_e is not None and e > cap_e) or (cap_b is not None and b > cap_b)

    if not _over(rem_e, rem_b):
        return 0, 0, 0, rem_e, rem_b
    where, params = scope_pred
    cols = f"cache_key, {_SAFE_BYTES} AS payload_bytes, last_accessed_at, created_at"
    victim_sql = (
        f"SELECT 'exact' AS kind, {cols} FROM {_EX_TBL} WHERE {where} AND pinned = 0 "
        f"UNION ALL SELECT 'document' AS kind, {cols} FROM {_DOC_TBL} "
        f"WHERE {where} AND pinned = 0 "
        "ORDER BY last_accessed_at ASC, created_at ASC, cache_key ASC, kind ASC"
    )
    evict_exact, evict_docs, freed = [], [], 0
    for row in conn.execute(victim_sql, params * 2):
        if not _over(rem_e, rem_b):
            break
        key, pbytes = str(row["cache_key"]), int(row["payload_bytes"])
        (evict_exact if row["kind"] == "exact" else evict_docs).append(key)
        rem_e, rem_b, freed = rem_e - 1, rem_b - pbytes, freed + pbytes
    _delete_key_chunks(conn, _EX_TBL, "cache_key", evict_exact)
    vecs = delete_exact_sidecars(conn, evict_exact)
    _delete_key_chunks(conn, _DOC_TBL, "cache_key", evict_docs)
    return len(evict_exact) + len(evict_docs), vecs, freed, rem_e, rem_b


class SQLiteCacheMaintenance:
    """Tenant-isolated cache entry inspection, pin/delete, and expiry/LRU sweeper."""

    def __init__(self, executor: SQLiteFastExecutor) -> None:
        self._executor = executor

    async def list_entries(
        self,
        *,
        scope: str | None = None,
        kind: EntryFilterKind = "all",
        query_filter: str | None = None,
        pinned_only: bool = False,
        include_expired: bool = False,
        limit: int = 50,
        offset: int = 0,
        now: datetime | None = None,
    ) -> tuple[list[cm.CacheEntrySummary], int]:
        """List cached entries and total count in one lock-free WAL read snapshot."""
        now_utc, scope_pred = _to_utc(now), storage_scope_predicate(scope)
        clean_kind: _ListKind = "all" if kind == "all" else _canonical_kind(kind)
        like_pat = _clean_like_pattern(query_filter)
        pin_only = _require_bool(pinned_only, "pinned_only")
        inc_exp = _require_bool(include_expired, "include_expired")
        page_lim = _require_int(limit, "limit", minimum=1)
        page_off = _require_int(offset, "offset", minimum=0)
        if scope_pred[0] == "1 = 0":
            return [], 0
        flags = (pin_only, inc_exp, int(now_utc.timestamp()))
        cnt_sql, pg_sql, params = _build_list_queries(scope_pred, clean_kind, like_pat, flags)

        def _read(conn: sqlite3.Connection) -> tuple[list[cm.CacheEntrySummary], int]:
            total = int(conn.execute(cnt_sql, params).fetchone()[0])
            rows = conn.execute(pg_sql, (*params, page_lim, page_off)).fetchall()
            return [_row_to_summary(row, now_utc) for row in rows], total

        return await self._executor.read(_read, snapshot=True)

    async def set_entry_pinned(
        self, *, scope: str | None, kind: EntryKind, cache_key: str, pinned: bool
    ) -> bool:
        """Pin or unpin one tenant-scoped cache entry, syncing vector pin state for exact rows."""
        where, params, entry_kind, table, key = _target_entry(scope, kind, cache_key)
        flag = int(_require_bool(pinned, "pinned"))
        if where == "1 = 0":
            return False

        def _write(conn: sqlite3.Connection) -> bool:
            sql = f"UPDATE {table} SET pinned = ? WHERE cache_key = ? AND {where} RETURNING scope"
            row = conn.execute(sql, (flag, key, *params)).fetchone()
            if row is not None and entry_kind == "exact":
                vec_sql = "UPDATE semantic_vectors SET pinned = ? WHERE exact_key = ? AND scope = ?"
                conn.execute(vec_sql, (flag, key, str(row[0])))
            return row is not None

        return await self._executor.write_tx(_write)

    async def delete_entry(self, *, scope: str | None, kind: EntryKind, cache_key: str) -> bool:
        """Delete one tenant-scoped cache entry and its exact sidecars atomically."""
        where, params, entry_kind, table, key = _target_entry(scope, kind, cache_key)
        if where == "1 = 0":
            return False

        def _write(conn: sqlite3.Connection) -> bool:
            sql = f"DELETE FROM {table} WHERE cache_key = ? AND {where}"
            deleted = conn.execute(sql, (key, *params)).rowcount > 0
            if deleted and entry_kind == "exact":
                delete_exact_sidecars(conn, (key,))
            return deleted

        return await self._executor.write_tx(_write)

    async def cleanup_expired_and_enforce_limits(
        self,
        *,
        scope: str | None = None,
        max_entries: int | None = None,
        max_bytes: int | None = None,
        event_retention_days: int | None = 30,
        now: datetime | None = None,
    ) -> cm.CacheCleanupResult:
        """Sweep expired unpinned rows, prune aged events, and enforce LRU/byte caps."""
        now_utc = _to_utc(now)
        store_pred, ev_pred = storage_scope_predicate(scope), scope_predicate(scope)
        now_ep = int(now_utc.timestamp())
        cap_e = None if max_entries is None else _require_int(max_entries, "max_entries", minimum=0)
        cap_b = None if max_bytes is None else _require_int(max_bytes, "max_bytes", minimum=0)
        ev_cutoff: int | None = None
        if event_retention_days is not None:
            days = _require_int(event_retention_days, "event_retention_days", minimum=1)
            if (ev_cutoff := now_ep - days * 86_400) < _MIN_I64:
                raise ValueError("event_retention_days exceeds 64-bit SQLite timestamp range")
        where, params = store_pred
        if where == "1 = 0":
            return cm.CacheCleanupResult(ran_at=now_utc)
        b = f"COALESCE(SUM({_SAFE_BYTES}), 0)"
        totals_sql = (
            f"SELECT (SELECT COUNT(*) FROM {_EX_TBL} WHERE {where})+"
            f"(SELECT COUNT(*) FROM {_DOC_TBL} WHERE {where}), "
            f"(SELECT {b} FROM {_EX_TBL} WHERE {where})+(SELECT {b} FROM {_DOC_TBL} WHERE {where})"
        )

        def _write(conn: sqlite3.Connection) -> cm.CacheCleanupResult:
            expired, exp_vecs, freed = _delete_expired(conn, store_pred, now_ep)
            if ev_cutoff is not None:
                ev_sql = f"DELETE FROM cache_events WHERE {ev_pred[0]} AND observed_at < ?"
                conn.execute(ev_sql, (*ev_pred[1], ev_cutoff))
            totals = conn.execute(totals_sql, params * 4).fetchone()
            evicted, ev_vecs, ev_freed, rem_e, rem_b = _evict_to_limits(
                conn, store_pred, int(totals[0]), int(totals[1]), (cap_e, cap_b)
            )
            return cm.CacheCleanupResult(
                expired_removed=expired,
                evicted_removed=evicted,
                vector_removed=exp_vecs + ev_vecs,
                freed_bytes=freed + ev_freed,
                remaining_entries=rem_e,
                remaining_bytes=rem_b,
                ran_at=now_utc,
            )

        return await self._executor.write_tx(_write)


__all__ = [
    "MAX_LIKE_PATTERN_BYTES",
    "EntryFilterKind",
    "EntryKind",
    "SQLiteCacheMaintenance",
    "delete_exact_sidecars",
    "storage_scope_predicate",
]
