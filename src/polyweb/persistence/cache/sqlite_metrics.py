"""Dedicated SQLite WAL batch event ingestion and SQL GROUP BY metrics snapshot."""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Final

from polyweb.models import cache as cm
from polyweb.persistence.cache.sqlite_schema import safe_cache_entry_label
from polyweb.persistence.sqlite_fast import SQLiteFastExecutor

type _SqlPred = tuple[str, tuple[Any, ...]]

_MIN_SQLITE_INT: Final[int] = -(1 << 63)
_MAX_SQLITE_INT: Final[int] = (1 << 63) - 1
_MIN_EPOCH: Final[int] = -62_135_596_800
_MAX_EPOCH: Final[int] = 253_402_300_799
_HIT_TIERS: Final[tuple[str, ...]] = ("bm25", "exact", "hybrid", "semantic", "upstream", "url")
_LOCAL_HIT_TIERS: Final[tuple[str, ...]] = ("bm25", "exact", "hybrid", "semantic", "url")
_HIT_SQL: Final[str] = f"hit = 1 AND tier IN ({', '.join(f'{t!r}' for t in _HIT_TIERS)})"
_LOCAL_HIT_SQL: Final[str] = (
    f"hit = 1 AND tier IN ({', '.join(f'{t!r}' for t in _LOCAL_HIT_TIERS)})"
)
_UPSTREAM_HIT_SQL: Final[str] = "hit = 1 AND tier = 'upstream'"
_MISS_SQL: Final[str] = "hit = 0 AND tier != 'bypass'"
_BYPASS_SQL: Final[str] = "hit = 0 AND tier = 'bypass'"
_EV_COLS: Final[tuple[str, ...]] = tuple(cm.CacheEventRecord.model_fields)
_INSERT_EVENT_SQL: Final[str] = (
    f"INSERT INTO cache_events ({', '.join(_EV_COLS)}) "
    f"VALUES ({', '.join(f':{col}' for col in _EV_COLS)})"
)
_SAVINGS_COND: Final[str] = (
    "CAST(estimated_savings_usd AS REAL) > 0.0 AND CAST(estimated_savings_usd AS REAL) < 9e999"
)
_SAVINGS_SQL: Final[str] = (
    f"COALESCE(SUM(CASE WHEN {_HIT_SQL} AND {_SAVINGS_COND} "
    "THEN CAST(estimated_savings_usd AS REAL) ELSE 0.0 END), 0.0)"
)
_LOCAL_SAVINGS_SQL: Final[str] = (
    f"COALESCE(SUM(CASE WHEN {_LOCAL_HIT_SQL} AND {_SAVINGS_COND} "
    "THEN CAST(estimated_savings_usd AS REAL) ELSE 0.0 END), 0.0)"
)
_UPSTREAM_SAVINGS_SQL: Final[str] = (
    f"COALESCE(SUM(CASE WHEN {_UPSTREAM_HIT_SQL} AND {_SAVINGS_COND} "
    "THEN CAST(estimated_savings_usd AS REAL) ELSE 0.0 END), 0.0)"
)
_UNPRICED_HITS_SQL: Final[str] = (
    f"COALESCE(SUM(CASE WHEN {_HIT_SQL} AND estimated_savings_usd = '{cm.UNAVAILABLE_COST_TEXT}' "
    "THEN 1 ELSE 0 END), 0)"
)
_BUCKET_FLOOR_SQL: Final[str] = (
    "CASE WHEN observed_at >= 0 OR observed_at % ? = 0 "
    "THEN (observed_at / ?) * ? ELSE ((observed_at / ?) - 1) * ? END"
)


def _ratio(num: int, denom: int) -> float:
    return round(num / denom, 4) if denom else 0.0


def _category(raw: str | None) -> cm.CacheVolatilityTier:
    try:
        return cm.CacheVolatilityTier(raw or "")
    except ValueError:
        return cm.CacheVolatilityTier.SEMI_STATIC


def _to_utc(value: datetime, name: str) -> datetime:
    if not isinstance(value, datetime):
        raise TypeError(f"{name} must be a timezone-aware datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    return value.astimezone(UTC)


def _utc_from_epoch(raw: Any) -> datetime:
    return datetime.fromtimestamp(max(_MIN_EPOCH, min(_MAX_EPOCH, int(raw))), tz=UTC)


def _positive_int(value: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an integer")
    if value < 1 or value > _MAX_SQLITE_INT:
        raise ValueError(f"{name} must be between 1 and {_MAX_SQLITE_INT}")
    return value


def _safe_decimal(raw: Any) -> Decimal:
    try:
        dec = Decimal(str(raw or "0"))
    except ArithmeticError:
        return Decimal("0")
    return dec if dec.is_finite() and dec >= 0 else Decimal("0")


def _real_to_decimal(raw: Any) -> Decimal:
    val = float(raw or 0.0)
    if not math.isfinite(val) or val <= 0.0:
        return Decimal("0")
    return Decimal(f"{val:.9f}".rstrip("0").rstrip(".") or "0")


def _round_ms(raw: Any) -> float:
    val = float(raw or 0.0)
    return round(val, 2) if math.isfinite(val) and val > 0.0 else 0.0


def _validate_scope(scope: str | None) -> str | None:
    if scope is None:
        return None
    if not isinstance(scope, str):
        raise TypeError("scope must be a string or None")
    if not (cleaned := scope.strip()):
        raise ValueError("scope must be a non-empty string")
    return cleaned


def scope_predicate(scope: str | None) -> _SqlPred:
    """Build a canonical fail-closed SQL predicate for global, account, or project scope."""
    cleaned = _validate_scope(scope)
    if cleaned is None:
        return "1 = 1", ()
    parts = cleaned.split(":")
    if "" in parts or not cleaned.isprintable() or cleaned != "".join(cleaned.split()):
        return "1 = 0", ()
    if len(parts) == 3 and parts[0] == "project":
        return "project_id = ? AND account_id = ?", (parts[2], parts[1])
    if len(parts) == 2 and parts[0] in ("account", "project"):
        return f"{parts[0]}_id = ?", (parts[1],)
    return "1 = 0", ()


def storage_scope_predicate(scope: str | None) -> _SqlPred:
    """Build a partition-strict fail-closed SQL predicate for cache storage tables."""
    where, params = scope_predicate(scope)
    if where in ("1 = 1", "1 = 0"):
        return where, params
    if where == "account_id = ?":
        return "scope = ? AND account_id = ?", (f"account:{params[0]}", params[0])
    if where == "project_id = ? AND account_id = ?":
        p, a = params
        return "scope = ? AND account_id = ? AND project_id = ?", (f"project:{a}:{p}", a, p)
    return r"project_id = ? AND scope LIKE 'project:%' ESCAPE '\'", params


def _validate_event_numbers(event: cm.CacheEventRecord) -> None:
    for field in ("lookup_ms", "model_inference_ms", "upstream_ms"):
        val = getattr(event, field)
        if val is not None and (not math.isfinite(val) or val < 0.0):
            raise ValueError(f"{field} must be finite and >= 0")
    if event.estimated_savings_usd is not None and (
        not event.estimated_savings_usd.is_finite() or event.estimated_savings_usd < 0
    ):
        raise ValueError("estimated_savings_usd must be finite and >= 0")


def _event_row_params(event: cm.CacheEventRecord) -> dict[str, Any]:
    if not isinstance(event, cm.CacheEventRecord):
        raise TypeError("events must contain CacheEventRecord instances")
    if event.hit is not (event.tier.value in _HIT_TIERS):
        raise ValueError(f"hit={event.hit} contradicts tier={event.tier.value!r}")
    _validate_event_numbers(event)
    return {
        **event.model_dump(mode="json"),
        **(
            {"estimated_savings_usd": cm.UNAVAILABLE_COST_TEXT}
            if event.estimated_savings_usd is None
            else {}
        ),
        "hit": int(event.hit),
        "query_preview": event.query_preview[:160] if event.query_preview else None,
        "observed_at": int(event.observed_at.astimezone(UTC).timestamp()),
    }


def _timeline_buckets(
    conn: sqlite3.Connection, win: _SqlPred, now_epoch: int, bucket_s: int
) -> list[cm.CacheTimeBucket]:
    where, params = win
    tier_sums = ", ".join(f"SUM(hit = 1 AND tier = '{t}') AS {t}_hits" for t in _HIT_TIERS)
    sql = (
        f"SELECT {_BUCKET_FLOOR_SQL} AS bucket_epoch, {tier_sums}, "
        f"SUM({_MISS_SQL}) AS misses, SUM({_BYPASS_SQL}) AS bypasses, "
        f"{_SAVINGS_SQL} AS savings_usd, "
        f"{_LOCAL_SAVINGS_SQL} AS local_savings_usd, "
        f"{_UPSTREAM_SAVINGS_SQL} AS upstream_savings_usd , "
        f"{_UNPRICED_HITS_SQL} AS unpriced_hits "
        f"FROM cache_events WHERE {where} GROUP BY bucket_epoch ORDER BY bucket_epoch ASC"
    )
    buckets: list[cm.CacheTimeBucket] = []
    for row in conn.execute(sql, ((bucket_s,) * 5) + params):
        counts: dict[str, Any] = {f"{t}_hits": int(row[f"{t}_hits"] or 0) for t in _HIT_TIERS}
        hits, misses = sum(counts.values()), int(row["misses"] or 0)
        local_sav = _real_to_decimal(row["local_savings_usd"])
        upstream_sav = _real_to_decimal(row["upstream_savings_usd"])
        counts.update(
            bucket_start=_utc_from_epoch(row["bucket_epoch"]),
            misses=misses,
            bypasses=int(row["bypasses"] or 0),
            hit_rate=_ratio(hits, hits + misses),
            savings_usd=local_sav + upstream_sav,
            local_savings_usd=local_sav,
            upstream_savings_usd=upstream_sav,
            unpriced_hits=int(row["unpriced_hits"] or 0),
        )
        buckets.append(cm.CacheTimeBucket.model_validate(counts))
    if not buckets:
        aligned = (now_epoch // bucket_s) * bucket_s
        buckets.append(cm.CacheTimeBucket(bucket_start=_utc_from_epoch(aligned)))
    return buckets


def _bucket_totals(buckets: list[cm.CacheTimeBucket]) -> dict[str, Any]:
    by_tier = {t: n for t in _HIT_TIERS if (n := sum(getattr(b, f"{t}_hits") for b in buckets))}
    upstream_hits = by_tier.get("upstream", 0)
    hits = sum(by_tier.values())
    local_hits = hits - upstream_hits
    misses = sum(b.misses for b in buckets)
    bypasses, cacheable = sum(b.bypasses for b in buckets), hits + misses
    local_savings = sum((b.local_savings_usd for b in buckets), Decimal("0"))
    upstream_savings = sum((b.upstream_savings_usd for b in buckets), Decimal("0"))
    return {
        "total_lookups": cacheable + bypasses,
        "total_hits": hits,
        "local_hits": local_hits,
        "upstream_hits": upstream_hits,
        "total_misses": misses,
        "total_bypasses": bypasses,
        "hit_rate": _ratio(hits, cacheable),
        "hits_by_tier": by_tier,
        "estimated_savings_usd": local_savings + upstream_savings,
        "local_savings_usd": local_savings,
        "upstream_savings_usd": upstream_savings,
        "unpriced_hits": sum(b.unpriced_hits for b in buckets),
        "quota_calls_avoided": hits,
    }


def _event_summary(
    conn: sqlite3.Connection, win: _SqlPred, buckets: list[cm.CacheTimeBucket]
) -> tuple[dict[str, Any], dict[str, tuple[int, int]]]:
    where, params = win
    lat_sql = (
        f"SELECT AVG(CASE WHEN {_HIT_SQL} AND lookup_ms >= 0.0 AND lookup_ms < 9e999 "
        "THEN CASE WHEN tier = 'upstream' THEN "
        "CASE WHEN upstream_ms >= 0.0 AND upstream_ms < 9e999 THEN lookup_ms + upstream_ms END "
        "ELSE lookup_ms END END), "
        f"AVG(CASE WHEN {_MISS_SQL} AND upstream_ms >= 0.0 AND upstream_ms < 9e999 "
        "THEN upstream_ms END), "
        f"AVG(CASE WHEN ({_HIT_SQL} OR hit = 0) AND lookup_ms >= 0.0 AND lookup_ms < 9e999 "
        "AND model_inference_ms >= 0.0 AND model_inference_ms < 9e999 "
        "THEN MAX(0.0, lookup_ms - model_inference_ms) END), "
        f"AVG(CASE WHEN {_LOCAL_HIT_SQL} AND lookup_ms >= 0.0 AND lookup_ms < 9e999 "
        "THEN lookup_ms END), "
        f"AVG(CASE WHEN {_UPSTREAM_HIT_SQL} AND lookup_ms >= 0.0 AND lookup_ms < 9e999 "
        "AND upstream_ms >= 0.0 AND upstream_ms < 9e999 THEN lookup_ms + upstream_ms END) "
        f"FROM cache_events WHERE {where}"
    )
    lat = conn.execute(lat_sql, params).fetchone()
    avg_hit, avg_miss = _round_ms(lat[0]), _round_ms(lat[1])
    bypass_sql = (
        "SELECT COALESCE(NULLIF(bypass_reason, ''), 'policy'), COUNT(*) FROM cache_events "
        f"WHERE {where} AND {_BYPASS_SQL} GROUP BY 1 ORDER BY 1 ASC"
    )
    cat_sql = (
        f"SELECT COALESCE(category, 'semi_static'), COALESCE(SUM({_HIT_SQL}), 0), "
        f"COALESCE(SUM({_MISS_SQL}), 0) FROM cache_events WHERE {where} GROUP BY 1"
    )
    cat_events: dict[str, tuple[int, int]] = {}
    for raw_cat, cat_h, cat_m in conn.execute(cat_sql, params):
        key = _category(raw_cat).value
        prev_h, prev_m = cat_events.get(key, (0, 0))
        cat_events[key] = (prev_h + int(cat_h), prev_m + int(cat_m))
    snap = _bucket_totals(buckets)
    snap.update(
        bypasses_by_reason={str(r[0]): int(r[1]) for r in conn.execute(bypass_sql, params)},
        avg_hit_latency_ms=avg_hit,
        avg_local_hit_latency_ms=_round_ms(lat[3]),
        avg_upstream_hit_latency_ms=_round_ms(lat[4]),
        avg_miss_latency_ms=avg_miss,
        avg_passthrough_ms=_round_ms(lat[2]),
        speedup_factor=round(avg_miss / avg_hit, 1) if avg_hit and avg_miss else None,
    )
    return snap, cat_events


def _populate_storage(
    conn: sqlite3.Connection,
    scope_pred: _SqlPred,
    now_epoch: int,
    cat_events: dict[str, tuple[int, int]],
    snap: dict[str, Any],
) -> None:
    where, params = scope_pred
    cols = "category, pinned, payload_bytes, expires_at, created_at, hit_count"
    sql = (
        "SELECT COALESCE(category, 'semi_static'), COUNT(*), COALESCE(SUM(pinned != 0), 0), "
        "COALESCE(SUM(MAX(0, payload_bytes)), 0), "
        "COALESCE(SUM(MAX(0, expires_at - created_at)), 0), "
        "COALESCE(SUM(MAX(0, hit_count)), 0), "
        "COALESCE(SUM(CASE WHEN hit_count >= 2 THEN hit_count ELSE 0 END), 0), "
        "COALESCE(SUM(hit_count <= 1), 0) FROM ("
        f"SELECT {cols} FROM exact_search_cache WHERE {where} AND expires_at > ? UNION ALL "
        f"SELECT {cols} FROM document_fetch_cache WHERE {where} AND expires_at > ?) GROUP BY 1"
    )
    cat_store: dict[str, list[int]] = {}
    entries_tot = bytes_tot = all_hits = multi_hits = one_hit = 0
    for r in conn.execute(sql, (*params, now_epoch, *params, now_epoch)):
        cnt, pin_cnt, pbytes, ttl_sum = int(r[1]), int(r[2]), int(r[3]), int(r[4])
        entries_tot, bytes_tot = entries_tot + cnt, bytes_tot + pbytes
        all_hits += int(r[5])
        multi_hits += int(r[6])
        one_hit += int(r[7])
        acc = cat_store.setdefault(_category(r[0]).value, [0, 0, 0, 0])
        acc[:] = [acc[0] + cnt, acc[1] + pin_cnt, acc[2] + pbytes, acc[3] + ttl_sum]
    categories = [
        cm.CacheCategoryStats(
            category=tier,
            entries=(st := cat_store.get(tier.value, [0, 0, 0, 0]))[0],
            pinned_entries=st[1],
            payload_bytes=st[2],
            hits=(ev := cat_events.get(tier.value, (0, 0)))[0],
            misses=ev[1],
            hit_rate=_ratio(ev[0], ev[0] + ev[1]),
            avg_ttl_seconds=st[3] // st[0] if st[0] else 0,
        )
        for tier in cm.CacheVolatilityTier
    ]
    snap["storage_entries"], snap["storage_bytes"] = entries_tot, bytes_tot
    snap["head_hit_share"] = _ratio(multi_hits, all_hits)
    snap["one_hit_tail_ratio"] = _ratio(one_hit, entries_tot)
    snap["categories"] = categories


def _hot_queries(
    conn: sqlite3.Connection, scope_pred: _SqlPred, now_epoch: int, top_n: int
) -> list[cm.HotQueryStat]:
    where, params = scope_pred
    cols = "provider, category, hit_count, pinned, estimated_unit_cost_usd, last_accessed_at"
    sql = (
        f"SELECT cache_key, 'search' AS kind, raw_query AS label, {cols} "
        f"FROM exact_search_cache WHERE {where} AND expires_at > ? AND hit_count > 0 UNION ALL "
        f"SELECT cache_key, 'fetch' AS kind, canonical_url AS label, {cols} "
        f"FROM document_fetch_cache WHERE {where} AND expires_at > ? AND hit_count > 0 "
        "ORDER BY hit_count DESC, last_accessed_at DESC, cache_key ASC LIMIT ?"
    )
    return [
        cm.HotQueryStat(
            label=safe_cache_entry_label(str(r["provider"]), str(r["kind"]), str(r["label"])),
            kind=str(r["kind"]),
            provider=str(r["provider"]),
            category=_category(r["category"]),
            hit_count=int(r["hit_count"]),
            pinned=bool(r["pinned"]),
            estimated_savings_usd=(
                None
                if r["estimated_unit_cost_usd"] == cm.UNAVAILABLE_COST_TEXT
                else _safe_decimal(r["estimated_unit_cost_usd"]) * int(r["hit_count"])
            ),
            last_accessed_at=_utc_from_epoch(r["last_accessed_at"]),
        )
        for r in conn.execute(sql, (*params, now_epoch, *params, now_epoch, top_n))
    ]


class SQLiteCacheMetrics:
    """SQLite WAL batch event ingestion and SQL GROUP BY metrics aggregation."""

    def __init__(self, executor: SQLiteFastExecutor) -> None:
        self._executor = executor

    async def record_events_batch(self, events: Iterable[cm.CacheEventRecord]) -> int:
        """Insert a batch of cache events in a single transaction; lock-free no-op if empty."""
        if isinstance(events, (str, bytes, bytearray, memoryview, Mapping)) or not isinstance(
            events, Iterable
        ):
            raise TypeError("events must be an iterable of CacheEventRecord")
        rows = [_event_row_params(event) for event in events]
        if not rows:
            return 0
        await self._executor.write_tx(lambda conn: conn.executemany(_INSERT_EVENT_SQL, rows))
        return len(rows)

    async def get_metrics_snapshot(
        self,
        *,
        scope: str | None = None,
        window_seconds: int | None = 86_400,
        bucket_seconds: int = 3_600,
        top_queries: int = 10,
        now: datetime | None = None,
    ) -> cm.CacheMetricsSnapshot:
        """Compute a lock-free WAL-snapshot metrics summary using pure SQL GROUP BY."""
        now_utc = datetime.now(UTC) if now is None else _to_utc(now, "now")
        now_epoch = int(now_utc.timestamp())
        ev_pred, store_pred = scope_predicate(scope), storage_scope_predicate(scope)
        bucket_s = _positive_int(bucket_seconds, "bucket_seconds")
        top_n = _positive_int(top_queries, "top_queries")
        sc_w, sc_p = ev_pred
        window_s: int | None = None
        if window_seconds is None:
            win: _SqlPred = (f"{sc_w} AND observed_at <= ?", (*sc_p, now_epoch))
        else:
            window_s = _positive_int(window_seconds, "window_seconds")
            if (window_start := now_epoch - window_s) < _MIN_SQLITE_INT:
                raise ValueError("window_seconds exceeds 64-bit SQLite timestamp range")
            win = (f"{sc_w} AND observed_at BETWEEN ? AND ?", (*sc_p, window_start, now_epoch))

        def _read(conn: sqlite3.Connection) -> cm.CacheMetricsSnapshot:
            buckets = _timeline_buckets(conn, win, now_epoch, bucket_s)
            snap, cat_events = _event_summary(conn, win, buckets)
            _populate_storage(conn, store_pred, now_epoch, cat_events, snap)
            if window_s is not None:
                resolved_hours = max(1, (window_s + 3599) // 3600)
            elif snap["total_lookups"] == 0:
                resolved_hours = 24
            else:
                earliest_epoch = int(buckets[0].bucket_start.timestamp())
                resolved_hours = max(1, (now_epoch - earliest_epoch + 3599) // 3600)
            snap.update(
                window_hours=resolved_hours,
                timeline=buckets,
                hot_queries=_hot_queries(conn, store_pred, now_epoch, top_n),
                generated_at=now_utc,
            )
            return cm.CacheMetricsSnapshot.model_validate(snap)

        return await self._executor.read(_read, snapshot=True)


__all__ = ["SQLiteCacheMetrics", "scope_predicate", "storage_scope_predicate"]
