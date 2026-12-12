"""Dedicated SQLite WAL store for L1 exact search, FTS5 sparse lookup, and L3 URL fetch."""

from __future__ import annotations

import re
import sqlite3
import zlib
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

from polyweb.models import cache as cm
from polyweb.persistence.cache.protocols import ExactPutResult
from polyweb.persistence.cache.sqlite_schema import ensure_cache_database
from polyweb.persistence.sqlite_fast import SQLiteFastExecutor

type _CacheModel = cm.ExactCacheEntry | cm.DocumentCacheEntry

_ZLIB_MAGIC: Final[bytes] = b"PWZ1"
_FTS_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"[^\W_]+", re.UNICODE)
_TS_COLS: Final[tuple[str, ...]] = ("created_at", "expires_at", "last_accessed_at")


def _upsert_sql(table: str, cls: type[_CacheModel], where: str, *, versioned: bool = False) -> str:
    cols = ["payload_blob" if f == "payload_json" else str(f) for f in cls.model_fields]
    if versioned:
        cols.remove("entry_version")
    skip = {"cache_key", "hit_count", "last_accessed_at"}
    sets = [f"{c} = excluded.{c}" for c in cols if c not in skip]
    sets.append(f"last_accessed_at = MAX({table}.last_accessed_at, excluded.last_accessed_at)")
    sets.append(f"hit_count = {table}.hit_count")
    if versioned:
        sets.append(f"entry_version = {table}.entry_version + 1")
    ins = [*cols, "entry_version"] if versioned else cols
    vals = [*(f":{c}" for c in cols), *(["1"] if versioned else [])]
    tail = " RETURNING entry_version" if versioned else ""
    return (
        f"INSERT INTO {table} ({', '.join(ins)}) VALUES ({', '.join(vals)}) "
        f"ON CONFLICT(cache_key) DO UPDATE SET {', '.join(sets)} WHERE {where}{tail}"
    )


_PUT_EXACT_SQL: Final[str] = _upsert_sql(
    "exact_search_cache",
    cm.ExactCacheEntry,
    "exact_search_cache.pinned = 0 AND (:replace = 1 OR exact_search_cache.expires_at <= "
    "excluded.created_at OR excluded.cached_limit >= exact_search_cache.cached_limit)",
    versioned=True,
)
_PUT_DOCUMENT_SQL: Final[str] = _upsert_sql(
    "document_fetch_cache", cm.DocumentCacheEntry, "document_fetch_cache.pinned = 0"
)


def compress_payload(payload_json: str) -> bytes:
    """Compress UTF-8 JSON with zlib (level 3) prefixed with magic bytes."""
    return _ZLIB_MAGIC + zlib.compress(payload_json.encode("utf-8"), level=3)


def decompress_payload(blob: bytes) -> str:
    """Decompress a stored payload blob back into UTF-8 JSON."""
    raw = zlib.decompress(blob[len(_ZLIB_MAGIC) :]) if blob.startswith(_ZLIB_MAGIC) else blob
    return raw.decode("utf-8")


def _epoch_seconds(value: datetime) -> int:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp must be timezone-aware")
    return int(value.astimezone(UTC).timestamp())


def _positive_int(value: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an integer")
    if value < 1:
        raise ValueError(f"{name} must be >= 1")
    return value


def _opt_ver(value: int | None) -> int | None:
    return None if value is None else _positive_int(value, "expected_entry_version")


def _category(raw: str | None) -> cm.CacheVolatilityTier:
    try:
        return cm.CacheVolatilityTier(raw or "")
    except ValueError:
        return cm.CacheVolatilityTier.SEMI_STATIC


def _safe_decimal(raw: Any) -> Decimal:
    try:
        val = Decimal(str(raw)) if raw else Decimal("0")
        return val if val.is_finite() and val >= 0 else Decimal("0")
    except ArithmeticError:
        return Decimal("0")


def _fts_match_expression(query: str) -> str:
    raw = [token.lower() for token in _FTS_TOKEN_RE.findall(query)]
    tokens = [token for token in raw if len(token) >= 2] or raw
    return " OR ".join(f'"{token}"' for token in list(dict.fromkeys(tokens))[:16])


def _row_to_model[ModelT: (cm.ExactCacheEntry, cm.DocumentCacheEntry)](
    raw_row: Mapping[str, Any], model_cls: type[ModelT]
) -> ModelT:
    data = dict(raw_row)
    data["payload_json"] = decompress_payload(bytes(data.pop("payload_blob")))
    data["category"], data["pinned"] = _category(data["category"]), bool(data["pinned"])
    data["estimated_unit_cost_usd"] = _safe_decimal(data["estimated_unit_cost_usd"])
    for col in _TS_COLS:
        data[col] = datetime.fromtimestamp(int(data[col]), tz=UTC)
    return model_cls.model_validate(data)


def _put_params(entry: _CacheModel) -> dict[str, Any]:
    data = entry.model_dump()
    blob = compress_payload(data.pop("payload_json"))
    data["payload_blob"], data["payload_bytes"] = blob, len(blob)
    data["project_id"], data["account_id"] = str(entry.project_id), str(entry.account_id)
    data["category"], data["pinned"] = entry.category.value, int(entry.pinned)
    data["estimated_unit_cost_usd"] = str(entry.estimated_unit_cost_usd)
    for col in _TS_COLS:
        data[col] = _epoch_seconds(data[col])
    return data


def _delete_exact_sidecars(conn: sqlite3.Connection, keys: Sequence[str]) -> None:
    for start in range(0, len(keys), 500):
        chunk = keys[start : start + 500]
        ph = ",".join("?" for _ in chunk)
        conn.execute(f"DELETE FROM exact_search_fts WHERE cache_key IN ({ph})", chunk)
        conn.execute(f"DELETE FROM semantic_vectors WHERE exact_key IN ({ph})", chunk)


class SQLiteCacheStore:
    """Dedicated ``polyweb-cache.db`` store for L1 exact, FTS5 BM25, and L3 URL fetch."""

    def __init__(self, database_path: Path | str) -> None:
        self._path = ensure_cache_database(database_path)
        self._executor = SQLiteFastExecutor(self._path)

    @property
    def database_path(self) -> Path:
        return self._path

    @property
    def executor(self) -> SQLiteFastExecutor:
        return self._executor

    async def aclose(self) -> None:
        """Close the underlying SQLite executor idempotently."""
        self._executor.close()

    async def _get_scoped[ModelT: (cm.ExactCacheEntry, cm.DocumentCacheEntry)](
        self,
        model_cls: type[ModelT],
        scopes: Sequence[str],
        keys: Mapping[str, str],
        now: datetime,
        include_expired: bool,
        record_hit: bool,
    ) -> ModelT | None:
        now_epoch, inc = _epoch_seconds(now), int(include_expired)
        lookups = list(dict.fromkeys((s, keys[s]) for s in scopes if s in keys))
        if not lookups:
            return None
        table = "exact_search_cache" if model_cls is cm.ExactCacheEntry else "document_fetch_cache"
        where = "cache_key = :k AND scope = :s AND (:inc = 1 OR expires_at > :now)"
        sql = (
            f"UPDATE {table} SET hit_count = hit_count + 1, "
            f"last_accessed_at = MAX(last_accessed_at, :now) WHERE {where} RETURNING *"
            if record_hit
            else f"SELECT * FROM {table} WHERE {where}"
        )

        def _query(conn: sqlite3.Connection) -> dict[str, Any] | None:
            for scope, key in lookups:
                args = {"k": key, "s": scope, "inc": inc, "now": now_epoch}
                if (row := conn.execute(sql, args).fetchone()) is not None:
                    return dict(row)
            return None

        if record_hit:
            raw = await self._executor.write_tx(_query)
        else:
            raw = await self._executor.read(_query, priority=True)
        return None if raw is None else _row_to_model(raw, model_cls)

    async def get_exact(
        self,
        *,
        scopes: Sequence[str],
        cache_key_by_scope: Mapping[str, str],
        now: datetime,
        include_expired: bool = False,
        record_hit: bool = True,
    ) -> cm.ExactCacheEntry | None:
        """Read an L1 exact entry in ``scopes`` precedence order."""
        return await self._get_scoped(
            cm.ExactCacheEntry, scopes, cache_key_by_scope, now, include_expired, record_hit
        )

    async def get_exact_by_key(
        self, *, cache_key: str, now: datetime, include_expired: bool = False
    ) -> cm.ExactCacheEntry | None:
        """Read an L1 exact entry by primary key without bumping hit counters."""
        args = (cache_key, int(include_expired), _epoch_seconds(now))
        sql = "SELECT * FROM exact_search_cache WHERE cache_key = ? AND (? = 1 OR expires_at > ?)"
        row = await self._executor.read(lambda c: c.execute(sql, args).fetchone(), priority=True)
        return None if row is None else _row_to_model(row, cm.ExactCacheEntry)

    async def put_exact(
        self, entry: cm.ExactCacheEntry, *, replace: bool = False
    ) -> ExactPutResult:
        """Atomically upsert an L1 entry and FTS5 index, never overwriting pinned rows."""
        params = {**_put_params(entry), "replace": int(replace)}

        def _write(conn: sqlite3.Connection) -> ExactPutResult:
            if (row := conn.execute(_PUT_EXACT_SQL, params).fetchone()) is None:
                return ExactPutResult(written=False, entry_version=None)
            conn.execute("DELETE FROM exact_search_fts WHERE cache_key = ?", (entry.cache_key,))
            conn.execute(
                "INSERT INTO exact_search_fts (cache_key, scope, context_hash, normalized_query) "
                "VALUES (:cache_key, :scope, :context_hash, :normalized_query)",
                params,
            )
            return ExactPutResult(written=True, entry_version=int(row["entry_version"]))

        return await self._executor.write_tx(_write)

    async def update_exact_classification(
        self,
        *,
        cache_key: str,
        category: cm.CacheVolatilityTier,
        sub_category: str | None,
        expires_at: datetime,
        expected_entry_version: int | None = None,
    ) -> bool:
        """Update volatility metadata on an unpinned L1 entry, guarded by ``entry_version``."""
        tier = cm.CacheVolatilityTier(category)
        exp, ver = _epoch_seconds(expires_at), _opt_ver(expected_entry_version)

        def _write(conn: sqlite3.Connection) -> bool:
            sql = (
                "UPDATE exact_search_cache SET category = ?, sub_category = ?, expires_at = ? "
                "WHERE cache_key = ? AND pinned = 0 AND (? IS NULL OR entry_version = ?)"
            )
            if not conn.execute(sql, (tier.value, sub_category, exp, cache_key, ver, ver)).rowcount:
                return False
            if tier is cm.CacheVolatilityTier.REALTIME:
                conn.execute("DELETE FROM semantic_vectors WHERE exact_key = ?", (cache_key,))
            else:
                conn.execute(
                    "UPDATE semantic_vectors SET category = ?, expires_at = ? "
                    "WHERE exact_key = ? AND (? IS NULL OR entry_version = ?)",
                    (tier.value, exp, cache_key, ver, ver),
                )
            return True

        return await self._executor.write_tx(_write)

    async def delete_exact_by_key(
        self,
        cache_key: str,
        *,
        expected_entry_version: int | None = None,
        include_pinned: bool = True,
    ) -> bool:
        """Atomically delete an L1 entry, its FTS5 row, and its SQLite vector pointers."""
        ver, inc_pin = _opt_ver(expected_entry_version), int(include_pinned)

        def _write(conn: sqlite3.Connection) -> bool:
            sql = (
                "DELETE FROM exact_search_cache WHERE cache_key = ? "
                "AND (? = 1 OR pinned = 0) AND (? IS NULL OR entry_version = ?)"
            )
            if not conn.execute(sql, (cache_key, inc_pin, ver, ver)).rowcount:
                return False
            _delete_exact_sidecars(conn, (cache_key,))
            return True

        return await self._executor.write_tx(_write)

    async def search_fts(
        self, *, scopes: Sequence[str], context_hash: str, query: str, now: datetime, limit: int = 5
    ) -> list[cm.SparseMatch]:
        """Run scoped FTS5 BM25 sparse search over unexpired, non-realtime L1 entries."""
        now_epoch, bounded = _epoch_seconds(now), min(_positive_int(limit, "limit"), 50)
        expr, unique_scopes = _fts_match_expression(query), list(dict.fromkeys(scopes))
        if not expr or not unique_scopes:
            return []
        ph = ",".join("?" for _ in unique_scopes)
        sql = (
            "SELECT e.cache_key AS exact_key, e.scope, e.normalized_query, e.raw_query, "
            "e.category, MAX(0.0, -bm25(exact_search_fts)) AS bm25_score "
            "FROM exact_search_fts AS f JOIN exact_search_cache AS e ON e.cache_key = f.cache_key "
            f"WHERE exact_search_fts MATCH ? AND e.scope IN ({ph}) "
            "AND e.context_hash = ? AND e.category != 'realtime' AND e.expires_at > ? "
            "ORDER BY bm25_score DESC, e.cache_key ASC LIMIT ?"
        )
        args = (expr, *unique_scopes, context_hash, now_epoch, bounded)
        rows = await self._executor.read(lambda c: c.execute(sql, args).fetchall())
        return [
            cm.SparseMatch.model_validate({**dict(r), "category": _category(r["category"])})
            for r in rows
        ]

    async def get_document(
        self,
        *,
        scopes: Sequence[str],
        cache_key_by_scope: Mapping[str, str],
        now: datetime,
        record_hit: bool = True,
    ) -> cm.DocumentCacheEntry | None:
        """Read an L3 URL document entry in ``scopes`` precedence order."""
        return await self._get_scoped(
            cm.DocumentCacheEntry, scopes, cache_key_by_scope, now, False, record_hit
        )

    async def put_document(self, entry: cm.DocumentCacheEntry) -> bool:
        """Upsert an L3 document entry, returning ``False`` when a pinned row blocks it."""
        params = _put_params(entry)
        return await self._executor.write_tx(
            lambda c: c.execute(_PUT_DOCUMENT_SQL, params).rowcount > 0
        )

    async def delete_document_by_key(self, cache_key: str, *, include_pinned: bool = True) -> bool:
        """Delete one L3 document entry by primary key."""
        sql = "DELETE FROM document_fetch_cache WHERE cache_key = ? AND (? = 1 OR pinned = 0)"
        args = (cache_key, int(include_pinned))
        return await self._executor.write_tx(lambda c: c.execute(sql, args).rowcount > 0)

    async def invalidate_scope(
        self, *, scope: str, include_pinned: bool = False
    ) -> tuple[int, int, list[str]]:
        """Atomically remove L1, FTS5, vector pointers, and L3 rows belonging to ``scope``."""
        args = (scope, int(include_pinned))
        pred = "WHERE scope = ? AND (? = 1 OR pinned = 0)"

        def _write(conn: sqlite3.Connection) -> tuple[int, int, list[str]]:
            cur = conn.execute(f"DELETE FROM exact_search_cache {pred} RETURNING cache_key", args)
            keys = [str(r["cache_key"]) for r in cur]
            _delete_exact_sidecars(conn, keys)
            docs = int(conn.execute(f"DELETE FROM document_fetch_cache {pred}", args).rowcount)
            return len(keys), docs, keys

        return await self._executor.write_tx(_write)


__all__ = ["SQLiteCacheStore", "compress_payload", "decompress_payload"]
