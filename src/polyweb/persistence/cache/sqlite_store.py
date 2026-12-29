"""Dedicated SQLite WAL store for L1 exact search, FTS5 sparse lookup, and L3 URL fetch."""

import logging
import re
import sqlite3
import zlib
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

from polyweb.models import cache as cm
from polyweb.persistence.cache import sqlite_maintenance as _maint
from polyweb.persistence.cache.protocols import EntryFilterKind, EntryKind, ExactPutResult
from polyweb.persistence.cache.sqlite_metrics import SQLiteCacheMetrics
from polyweb.persistence.cache.sqlite_schema import ensure_cache_database
from polyweb.persistence.sqlite_fast import SQLiteFastExecutor

type _CacheModel = cm.ExactCacheEntry | cm.DocumentCacheEntry
_LOGGER = logging.getLogger(__name__)
_ZLIB_MAGIC: Final[bytes] = b"PWZ1"
MAX_DECOMPRESSED_PAYLOAD_BYTES: Final[int] = 16 * 1024 * 1024
_MAX_SQLITE_INT: Final[int] = (1 << 63) - 1
_FTS_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"[^\W_]+", re.UNICODE)
_TS_COLS: Final[tuple[str, ...]] = ("created_at", "expires_at", "last_accessed_at")


def _upsert_sql(table: str, cls: type[_CacheModel], allow: str, returning: str = "") -> str:
    cols = ["payload_blob" if f == "payload_json" else str(f) for f in cls.model_fields]
    skip = {"cache_key", "hit_count", "last_accessed_at"}
    sets = [f"{c}=excluded.{c}" for c in cols if c not in skip]
    sets.append(f"last_accessed_at=MAX({table}.last_accessed_at,excluded.last_accessed_at)")
    sets.append(f"hit_count={table}.hit_count")
    vals = ",".join(f":{c}" for c in cols)
    return (
        f"INSERT INTO {table} ({','.join(cols)}) VALUES ({vals}) "
        f"ON CONFLICT(cache_key) DO UPDATE SET {','.join(sets)} "
        f"WHERE pinned=0 AND (:replace=1 OR expires_at<=MAX(excluded.created_at,"
        f"excluded.last_accessed_at) OR {allow}){returning}"
    )


_PUT_EXACT_SQL: Final[str] = _upsert_sql(
    "exact_search_cache",
    cm.ExactCacheEntry,
    "excluded.cached_limit>=cached_limit",
    " RETURNING entry_version",
)
_PUT_DOCUMENT_SQL: Final[str] = _upsert_sql(
    "document_fetch_cache",
    cm.DocumentCacheEntry,
    "excluded.max_chars IS NULL OR (max_chars IS NOT NULL AND excluded.max_chars>=max_chars)",
)
_NEXT_VERSION_SQL: Final[str] = (
    "SELECT MAX(0, COALESCE((SELECT CAST(value AS INTEGER) FROM cache_meta WHERE key = "
    "'entry_version_seq'), 0), COALESCE((SELECT MAX(entry_version) FROM exact_search_cache), 0))"
)
_HIT_BUMP_SET_SQL: Final[str] = (
    f"hit_count = CASE WHEN typeof(hit_count) != 'integer' OR hit_count < 0 THEN :delta "
    f"WHEN hit_count >= {_MAX_SQLITE_INT} - :delta THEN {_MAX_SQLITE_INT} "
    "ELSE hit_count + :delta END, "
    "last_accessed_at = CASE WHEN typeof(last_accessed_at) != 'integer' "
    "OR last_accessed_at < :ts THEN :ts ELSE last_accessed_at END"
)


def compress_payload(payload_json: str) -> bytes:
    """Compress UTF-8 JSON with zlib (level 3) prefixed with magic bytes."""
    return _ZLIB_MAGIC + zlib.compress(payload_json.encode("utf-8"), level=3)


def decompress_payload(blob: bytes, *, max_bytes: int = MAX_DECOMPRESSED_PAYLOAD_BYTES) -> str:
    """Decompress a stored payload blob back into UTF-8 JSON with a hard size cap."""
    limit = _positive_int(max_bytes, "max_bytes")
    if blob.startswith(_ZLIB_MAGIC):
        obj = zlib.decompressobj()
        raw = obj.decompress(blob[len(_ZLIB_MAGIC) :], limit + 1)
        if len(raw) > limit or obj.unconsumed_tail or not obj.eof:
            raise ValueError("compressed payload exceeds size limit or is truncated")
        return raw.decode("utf-8")
    if len(blob) > limit:
        raise ValueError("payload exceeds size limit")
    return blob.decode("utf-8")


def _epoch_seconds(value: object) -> int:
    if not isinstance(value, datetime):
        raise TypeError("timestamp must be a timezone-aware datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp must be timezone-aware")
    return int(value.astimezone(UTC).timestamp())


def _positive_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an integer")
    if value < 1:
        raise ValueError(f"{name} must be >= 1")
    if value > _MAX_SQLITE_INT:
        raise ValueError(f"{name} must be <= {_MAX_SQLITE_INT}")
    return value


def _touch_row(key: object, value: object) -> dict[str, int | str]:
    if not isinstance(key, str):
        raise TypeError("cache_key must be a non-empty string")
    if not key.strip():
        raise ValueError("cache_key must be a non-empty string")
    if not isinstance(value, tuple) or len(value) != 2:
        raise TypeError("touch value must be a (count, touched_at) 2-tuple")
    return {"delta": _positive_int(value[0], "count"), "ts": _epoch_seconds(value[1]), "key": key}


def _prepare_touch_rows(
    touches: Mapping[str, tuple[int, datetime]],
) -> list[dict[str, int | str]]:
    if not isinstance(touches, Mapping):
        raise TypeError("touches must be a mapping of cache_key -> (count, touched_at)")
    return [_touch_row(key, value) for key, value in touches.items()]


def _bool_flag(value: bool, name: str) -> int:
    if not isinstance(value, bool):
        raise TypeError(f"{name} must be a bool")
    return int(value)


def _unique_scopes(scopes: Sequence[str]) -> list[str]:
    if isinstance(scopes, (str, bytes, bytearray)):
        raise TypeError("scopes must be a sequence of scope strings, not str or bytes")
    return list(dict.fromkeys(scopes))


def _opt_ver(value: int | None) -> int | None:
    return None if value is None else _positive_int(value, "expected_entry_version")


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


def _decode_row[ModelT: (cm.ExactCacheEntry, cm.DocumentCacheEntry)](
    raw_row: Mapping[str, Any], model_cls: type[ModelT]
) -> ModelT | None:
    try:
        data = dict(raw_row)
        data["payload_json"] = decompress_payload(bytes(data.pop("payload_blob")))
        data["category"], data["pinned"] = _category(data["category"]), bool(data["pinned"])
        data["origin"] = _origin(data.get("origin"))
        if data["estimated_unit_cost_usd"] == cm.UNAVAILABLE_COST_TEXT:
            data["estimated_unit_cost_usd"] = None
        else:
            try:
                cost = Decimal(str(data["estimated_unit_cost_usd"] or "0"))
            except ArithmeticError:
                cost = Decimal("0")
            data["estimated_unit_cost_usd"] = (
                cost if cost.is_finite() and cost >= 0 else Decimal("0")
            )
        data.update({col: datetime.fromtimestamp(int(data[col]), tz=UTC) for col in _TS_COLS})
        return model_cls.model_validate(data)
    except (zlib.error, UnicodeDecodeError, ValueError, TypeError) as exc:
        _LOGGER.warning("Skipping corrupt %s %r: %s", model_cls.__name__, raw_row["cache_key"], exc)
        return None


def _put_params(entry: _CacheModel, *, replace: bool) -> dict[str, Any]:
    pinned, repl = _bool_flag(entry.pinned, "pinned"), _bool_flag(replace, "replace")
    data = entry.model_dump()
    blob = compress_payload(data.pop("payload_json"))
    data["payload_blob"], data["payload_bytes"] = blob, len(blob)
    data["project_id"], data["account_id"] = str(entry.project_id), str(entry.account_id)
    data["category"], data["origin"], data["pinned"] = (
        entry.category.value,
        entry.origin.value,
        pinned,
    )
    c = entry.estimated_unit_cost_usd
    data["estimated_unit_cost_usd"] = cm.UNAVAILABLE_COST_TEXT if c is None else str(c)
    data["replace"] = repl
    data.update({col: _epoch_seconds(data[col]) for col in _TS_COLS})
    return data


class SQLiteCacheStore:
    """Dedicated ``polyweb-cache.db`` store for L1 exact, FTS5 BM25, and L3 URL fetch."""

    def __init__(self, database_path: Path | str) -> None:
        self.database_path = ensure_cache_database(database_path)
        self.executor = SQLiteFastExecutor(self.database_path)
        self.metrics = SQLiteCacheMetrics(self.executor)
        self.maintenance = _maint.SQLiteCacheMaintenance(self.executor)

    async def aclose(self) -> None:
        self.executor.close()

    async def _get_scoped[ModelT: (cm.ExactCacheEntry, cm.DocumentCacheEntry)](
        self,
        model_cls: type[ModelT],
        scopes: Sequence[str],
        keys: Mapping[str, str],
        now: datetime,
        include_expired: bool,
        record_hit: bool,
    ) -> ModelT | None:
        now_epoch, inc = _epoch_seconds(now), _bool_flag(include_expired, "include_expired")
        bump = _bool_flag(record_hit, "record_hit")
        lookups = [(s, keys[s]) for s in _unique_scopes(scopes) if s in keys]
        if not lookups:
            return None
        table = "exact_search_cache" if model_cls is cm.ExactCacheEntry else "document_fetch_cache"
        sql = f"SELECT * FROM {table} WHERE cache_key=? AND scope=? AND (?=1 OR expires_at>?)"

        def _read(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            rows = (conn.execute(sql, (k, s, inc, now_epoch)).fetchone() for s, k in lookups)
            return [dict(r) for r in rows if r is not None]

        candidates = await self.executor.read(_read, priority=True)
        entry = next((e for r in candidates if (e := _decode_row(r, model_cls)) is not None), None)
        if entry is None or not bump or entry.expires_at <= now:
            return entry
        hit_sql = (
            f"UPDATE {table} SET {_HIT_BUMP_SET_SQL} "
            "WHERE cache_key=:key AND scope=:scope AND expires_at>:ts "
            "RETURNING hit_count, last_accessed_at"
        )
        hit_args = {"delta": 1, "ts": now_epoch, "key": entry.cache_key, "scope": entry.scope}
        row = await self.executor.write_tx(lambda c: c.execute(hit_sql, hit_args).fetchone())
        if row is None:
            return entry
        ts = datetime.fromtimestamp(int(row[1]), tz=UTC)
        return entry.model_copy(update={"hit_count": int(row[0]), "last_accessed_at": ts})

    async def get_exact(
        self,
        *,
        scopes: Sequence[str],
        cache_key_by_scope: Mapping[str, str],
        now: datetime,
        include_expired: bool = False,
        record_hit: bool = True,
    ) -> cm.ExactCacheEntry | None:
        return await self._get_scoped(
            cm.ExactCacheEntry, scopes, cache_key_by_scope, now, include_expired, record_hit
        )

    async def get_exact_by_key(
        self, *, cache_key: str, now: datetime, include_expired: bool = False
    ) -> cm.ExactCacheEntry | None:
        args = (cache_key, _bool_flag(include_expired, "include_expired"), _epoch_seconds(now))
        sql = "SELECT * FROM exact_search_cache WHERE cache_key = ? AND (? = 1 OR expires_at > ?)"
        row = await self.executor.read(lambda c: c.execute(sql, args).fetchone(), priority=True)
        return None if row is None else _decode_row(dict(row), cm.ExactCacheEntry)

    async def put_exact(
        self, entry: cm.ExactCacheEntry, *, replace: bool = False
    ) -> ExactPutResult:
        params = _put_params(entry, replace=replace)

        def _write(conn: sqlite3.Connection) -> ExactPutResult:
            params["entry_version"] = int(conn.execute(_NEXT_VERSION_SQL).fetchone()[0]) + 1
            if (row := conn.execute(_PUT_EXACT_SQL, params).fetchone()) is None:
                return ExactPutResult(written=False)
            ver = int(row["entry_version"])
            conn.execute(
                "INSERT INTO cache_meta (key, value) VALUES ('entry_version_seq', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(ver),),
            )
            _maint.delete_exact_sidecars(conn, (entry.cache_key,))
            conn.execute(
                "INSERT INTO exact_search_fts (cache_key, scope, context_hash, normalized_query) "
                "VALUES (:cache_key, :scope, :context_hash, :normalized_query)",
                params,
            )
            return ExactPutResult(written=True, entry_version=ver)

        return await self.executor.write_tx(_write)

    async def update_exact_classification(
        self,
        *,
        cache_key: str,
        category: cm.CacheVolatilityTier,
        sub_category: str | None,
        expires_at: datetime,
        expected_entry_version: int | None = None,
    ) -> bool:
        tier = cm.CacheVolatilityTier(category)
        exp, ver = _epoch_seconds(expires_at), _opt_ver(expected_entry_version)

        def _write(conn: sqlite3.Connection) -> bool:
            sql = (
                "UPDATE exact_search_cache SET category=?, sub_category=?, expires_at=? "
                "WHERE cache_key=? AND pinned=0 AND category != 'realtime' "
                "AND (? IS NULL OR entry_version=?)"
            )
            if not conn.execute(sql, (tier.value, sub_category, exp, cache_key, ver, ver)).rowcount:
                return False
            if tier is cm.CacheVolatilityTier.REALTIME:
                conn.execute("DELETE FROM semantic_vectors WHERE exact_key = ?", (cache_key,))
            else:
                conn.execute(
                    "UPDATE semantic_vectors SET category=?, expires_at=? "
                    "WHERE exact_key=? AND (? IS NULL OR entry_version=?)",
                    (tier.value, exp, cache_key, ver, ver),
                )
            return True

        return await self.executor.write_tx(_write)

    async def delete_exact_by_key(
        self,
        cache_key: str,
        *,
        expected_entry_version: int | None = None,
        include_pinned: bool = True,
    ) -> bool:
        ver = _opt_ver(expected_entry_version)
        inc_pin = _bool_flag(include_pinned, "include_pinned")

        def _write(conn: sqlite3.Connection) -> bool:
            sql = (
                "DELETE FROM exact_search_cache WHERE cache_key=? "
                "AND (?=1 OR pinned=0) AND (? IS NULL OR entry_version=?)"
            )
            if not conn.execute(sql, (cache_key, inc_pin, ver, ver)).rowcount:
                return False
            _maint.delete_exact_sidecars(conn, (cache_key,))
            return True

        return await self.executor.write_tx(_write)

    async def search_fts(
        self, *, scopes: Sequence[str], context_hash: str, query: str, now: datetime, limit: int = 5
    ) -> list[cm.SparseMatch]:
        now_epoch, bounded = _epoch_seconds(now), min(_positive_int(limit, "limit"), 50)
        raw = [tok.lower() for tok in _FTS_TOKEN_RE.findall(query)]
        tokens = [tok for tok in raw if len(tok) >= 2] or raw
        expr = " OR ".join(f'"{tok}"' for tok in list(dict.fromkeys(tokens))[:16])
        unique_scopes = _unique_scopes(scopes)
        if not expr or not unique_scopes:
            return []
        ph = ",".join("?" for _ in unique_scopes)
        sql = (
            "SELECT e.cache_key AS exact_key,e.scope,e.normalized_query,e.raw_query,e.category,"
            "MAX(0.0,-bm25(exact_search_fts)) AS bm25_score FROM exact_search_fts f "
            f"JOIN exact_search_cache e ON e.cache_key=f.cache_key WHERE exact_search_fts MATCH ? "
            f"AND e.scope IN ({ph}) AND e.context_hash=? AND e.category!='realtime' "
            "AND e.expires_at>? ORDER BY bm25_score DESC,e.cache_key ASC LIMIT ?"
        )
        args = (expr, *unique_scopes, context_hash, now_epoch, bounded)
        rows = await self.executor.read(lambda c: c.execute(sql, args).fetchall())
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
        return await self._get_scoped(
            cm.DocumentCacheEntry, scopes, cache_key_by_scope, now, False, record_hit
        )

    async def put_document(self, entry: cm.DocumentCacheEntry, *, replace: bool = False) -> bool:
        sql, params = _PUT_DOCUMENT_SQL, _put_params(entry, replace=replace)
        return await self.executor.write_tx(lambda c: c.execute(sql, params).rowcount > 0)

    async def _touch_batch(self, table: str, touches: Mapping[str, tuple[int, datetime]]) -> int:
        rows = _prepare_touch_rows(touches)
        if not rows:
            return 0
        sql = f"UPDATE {table} SET {_HIT_BUMP_SET_SQL} WHERE cache_key = :key AND expires_at > :ts"
        return await self.executor.write_tx(lambda conn: int(conn.executemany(sql, rows).rowcount))

    async def touch_exact_batch(self, touches: Mapping[str, tuple[int, datetime]]) -> int:
        """Coalesce L1 exact-search hit touches in one SQLite write transaction.

        Uses hit-time validity (``expires_at > touched_at`` UTC; coalesced max(ts) fails closed).
        """
        return await self._touch_batch("exact_search_cache", touches)

    async def touch_document_batch(self, touches: Mapping[str, tuple[int, datetime]]) -> int:
        """Coalesce L3 document-fetch hit touches in one SQLite write transaction.

        Uses hit-time validity (``expires_at > touched_at`` UTC; coalesced max(ts) fails closed).
        """
        return await self._touch_batch("document_fetch_cache", touches)

    async def delete_document_by_key(self, cache_key: str, *, include_pinned: bool = True) -> bool:
        sql = "DELETE FROM document_fetch_cache WHERE cache_key = ? AND (? = 1 OR pinned = 0)"
        args = (cache_key, _bool_flag(include_pinned, "include_pinned"))
        return await self.executor.write_tx(lambda c: c.execute(sql, args).rowcount > 0)

    async def invalidate_scope(
        self, *, scope: str, include_pinned: bool = False
    ) -> tuple[int, int, list[str]]:
        inc_pin = _bool_flag(include_pinned, "include_pinned")
        args, pred = (scope, inc_pin), "WHERE scope = ? AND (? = 1 OR pinned = 0)"

        def _write(conn: sqlite3.Connection) -> tuple[int, int, list[str]]:
            cur = conn.execute(f"DELETE FROM exact_search_cache {pred} RETURNING cache_key", args)
            keys = [str(r["cache_key"]) for r in cur]
            if inc_pin:
                conn.execute("DELETE FROM exact_search_fts WHERE scope = ?", (scope,))
                conn.execute("DELETE FROM semantic_vectors WHERE scope = ?", (scope,))
            else:
                _maint.delete_exact_sidecars(conn, keys)
            docs = int(conn.execute(f"DELETE FROM document_fetch_cache {pred}", args).rowcount)
            return len(keys), docs, keys

        return await self.executor.write_tx(_write)

    async def record_events_batch(self, events: Iterable[cm.CacheEventRecord]) -> int:
        return await self.metrics.record_events_batch(events)

    async def get_metrics_snapshot(
        self,
        *,
        scope: str | None = None,
        window_seconds: int | None = 86_400,
        bucket_seconds: int = 3_600,
        top_queries: int = 10,
        now: datetime | None = None,
    ) -> cm.CacheMetricsSnapshot:
        return await self.metrics.get_metrics_snapshot(
            scope=scope,
            window_seconds=window_seconds,
            bucket_seconds=bucket_seconds,
            top_queries=top_queries,
            now=now,
        )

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
        return await self.maintenance.list_entries(
            scope=scope,
            kind=kind,
            query_filter=query_filter,
            pinned_only=pinned_only,
            include_expired=include_expired,
            limit=limit,
            offset=offset,
            now=now,
        )

    async def set_entry_pinned(
        self, *, scope: str | None, kind: EntryKind, cache_key: str, pinned: bool
    ) -> bool:
        return await self.maintenance.set_entry_pinned(
            scope=scope, kind=kind, cache_key=cache_key, pinned=pinned
        )

    async def delete_entry(self, *, scope: str | None, kind: EntryKind, cache_key: str) -> bool:
        return await self.maintenance.delete_entry(scope=scope, kind=kind, cache_key=cache_key)

    async def cleanup_expired_and_enforce_limits(
        self,
        *,
        scope: str | None = None,
        max_entries: int | None = None,
        max_bytes: int | None = None,
        event_retention_days: int | None = 30,
        now: datetime | None = None,
    ) -> cm.CacheCleanupResult:
        return await self.maintenance.cleanup_expired_and_enforce_limits(
            scope=scope,
            max_entries=max_entries,
            max_bytes=max_bytes,
            event_retention_days=event_retention_days,
            now=now,
        )
