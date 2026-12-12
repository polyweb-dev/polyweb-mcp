"""Dedicated SQLite WAL batch event ingestion and SQL GROUP BY metrics snapshot."""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Final

from polyweb.models import cache as cm
from polyweb.persistence.cache.sqlite_store import _category, _epoch_seconds, _positive_int
from polyweb.persistence.sqlite_fast import SQLiteFastExecutor

type _SqlPred = tuple[str, tuple[Any, ...]]

_HIT_TIERS: Final[tuple[str, ...]] = ("bm25", "exact", "hybrid", "semantic", "url")
_EV_COLS: Final[tuple[str, ...]] = tuple(cm.CacheEventRecord.model_fields)
_INSERT_EVENT_SQL: Final[str] = (
    f"INSERT INTO cache_events ({', '.join(_EV_COLS)}) "
    f"VALUES ({', '.join(f':{col}' for col in _EV_COLS)})"
)
_SAVINGS_SQL: Final[str] = (
    "COALESCE(SUM(CASE WHEN hit = 1 AND CAST(estimated_savings_usd AS REAL) > 0.0 "
    "THEN CAST(estimated_savings_usd AS REAL) ELSE 0.0 END), 0.0)"
)


def _ratio(num: int, denom: int) -> float:
    return round(num / denom, 4) if denom else 0.0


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


def _event_scope_predicate(scope: str | None) -> _SqlPred:
    if scope is None:
        return "1 = 1", ()
    parts = scope.split(":")
    if "" in parts or scope != "".join(scope.split()):
        return "1 = 0", ()
    if len(parts) == 3 and parts[0] == "project":
        return "project_id = ? AND account_id = ?", (parts[2], parts[1])
    if len(parts) == 2 and parts[0] in ("account", "project"):
        return f"{parts[0]}_id = ?", (parts[1],)
    return "1 = 0", ()


def _event_row_params(event: cm.CacheEventRecord) -> dict[str, Any]:
    if not isinstance(event, cm.CacheEventRecord):
        raise TypeError("events must contain CacheEventRecord instances")
    return {
        **event.model_dump(mode="json"),
        "hit": int(event.hit),
        "query_preview": event.query_preview[:160] if event.query_preview else None,
        "observed_at": _epoch_seconds(event.observed_at),
    }


def _timeline_buckets(
    conn: sqlite3.Connection, win: _SqlPred, now_epoch: int, bucket_s: int
) -> list[cm.CacheTimeBucket]:
    where, params = win
    tier_sums = ", ".join(f"SUM(hit = 1 AND tier = '{t}') AS {t}_hits" for t in _HIT_TIERS)
    sql = (
        f"SELECT (observed_at / ?) * ? AS bucket_epoch, {tier_sums}, "
        "SUM(hit = 0 AND tier != 'bypass') AS misses, "
        f"SUM(hit = 0 AND tier = 'bypass') AS bypasses, {_SAVINGS_SQL} AS savings_usd "
        f"FROM cache_events WHERE {where} GROUP BY bucket_epoch ORDER BY bucket_epoch ASC"
    )
    buckets: list[cm.CacheTimeBucket] = []
    for row in conn.execute(sql, (bucket_s, bucket_s, *params)):
        counts: dict[str, Any] = {f"{t}_hits": int(row[f"{t}_hits"] or 0) for t in _HIT_TIERS}
        hits, misses = sum(counts.values()), int(row["misses"] or 0)
        counts.update(
            bucket_start=datetime.fromtimestamp(int(row["bucket_epoch"]), tz=UTC),
            misses=misses,
            bypasses=int(row["bypasses"] or 0),
            hit_rate=_ratio(hits, hits + misses),
            savings_usd=_real_to_decimal(row["savings_usd"]),
        )
        buckets.append(cm.CacheTimeBucket.model_validate(counts))
    if not buckets:
        aligned = (now_epoch // bucket_s) * bucket_s
        buckets.append(cm.CacheTimeBucket(bucket_start=datetime.fromtimestamp(aligned, tz=UTC)))
    return buckets


def _event_summary(
    conn: sqlite3.Connection, win: _SqlPred, buckets: list[cm.CacheTimeBucket]
) -> tuple[dict[str, Any], dict[str, tuple[int, int]]]:
    where, params = win
    lat_sql = (
        "SELECT AVG(CASE WHEN hit = 1 THEN lookup_ms END), "
        "AVG(CASE WHEN hit = 0 AND tier != 'bypass' THEN upstream_ms END), "
        f"AVG(MAX(0.0, lookup_ms - model_inference_ms)), {_SAVINGS_SQL} "
        f"FROM cache_events WHERE {where}"
    )
    lat = conn.execute(lat_sql, params).fetchone()
    avg_hit, avg_miss = _round_ms(lat[0]), _round_ms(lat[1])
    bypass_sql = (
        "SELECT COALESCE(NULLIF(bypass_reason, ''), 'policy'), COUNT(*) FROM cache_events "
        f"WHERE {where} AND hit = 0 AND tier = 'bypass' GROUP BY 1 ORDER BY 1 ASC"
    )
    cat_sql = (
        "SELECT COALESCE(category, 'semi_static'), COALESCE(SUM(hit = 1), 0), "
        f"COALESCE(SUM(hit = 0 AND tier != 'bypass'), 0) FROM cache_events WHERE {where} GROUP BY 1"
    )
    cat_events: dict[str, tuple[int, int]] = {}
    for raw_cat, cat_h, cat_m in conn.execute(cat_sql, params):
        key = _category(raw_cat).value
        prev_h, prev_m = cat_events.get(key, (0, 0))
        cat_events[key] = (prev_h + int(cat_h), prev_m + int(cat_m))
    by_tier = {t: n for t in _HIT_TIERS if (n := sum(getattr(b, f"{t}_hits") for b in buckets))}
    hits, misses = sum(by_tier.values()), sum(b.misses for b in buckets)
    bypasses, cacheable = sum(b.bypasses for b in buckets), hits + misses
    snap: dict[str, Any] = {
        "total_lookups": cacheable + bypasses,
        "total_hits": hits,
        "total_misses": misses,
        "total_bypasses": bypasses,
        "hit_rate": _ratio(hits, cacheable),
        "hits_by_tier": by_tier,
        "bypasses_by_reason": {str(r[0]): int(r[1]) for r in conn.execute(bypass_sql, params)},
        "estimated_savings_usd": _real_to_decimal(lat[3]),
        "quota_calls_avoided": hits,
        "avg_hit_latency_ms": avg_hit,
        "avg_miss_latency_ms": avg_miss,
        "avg_passthrough_ms": _round_ms(lat[2]),
        "speedup_factor": round(avg_miss / avg_hit, 1) if avg_hit and avg_miss else None,
    }
    return snap, cat_events


def _populate_storage(
    conn: sqlite3.Connection,
    entry_pred: _SqlPred,
    now_epoch: int,
    cat_events: dict[str, tuple[int, int]],
    snap: dict[str, Any],
) -> None:
    where, params = entry_pred
    cols = "category, pinned, payload_bytes, expires_at, created_at, hit_count"
    sql = (
        "SELECT COALESCE(category, 'semi_static'), COUNT(*), COALESCE(SUM(pinned != 0), 0), "
        "COALESCE(SUM(payload_bytes), 0), COALESCE(SUM(MAX(0, expires_at - created_at)), 0), "
        "COALESCE(SUM(hit_count), 0), "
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
    conn: sqlite3.Connection, entry_pred: _SqlPred, now_epoch: int, top_n: int
) -> list[cm.HotQueryStat]:
    where, params = entry_pred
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
            label=str(r["label"]),
            kind=str(r["kind"]),
            provider=str(r["provider"]),
            category=_category(r["category"]),
            hit_count=int(r["hit_count"]),
            pinned=bool(r["pinned"]),
            estimated_savings_usd=_safe_decimal(r["estimated_unit_cost_usd"]) * int(r["hit_count"]),
            last_accessed_at=datetime.fromtimestamp(int(r["last_accessed_at"]), tz=UTC),
        )
        for r in conn.execute(sql, (*params, now_epoch, *params, now_epoch, top_n))
    ]


class SQLiteCacheMetrics:
    """SQLite WAL batch event ingestion and SQL GROUP BY metrics aggregation."""

    def __init__(self, executor: SQLiteFastExecutor) -> None:
        self._executor = executor

    async def record_events_batch(self, events: Sequence[cm.CacheEventRecord]) -> int:
        """Insert a batch of cache events in a single transaction; lock-free no-op if empty."""
        if isinstance(events, (str, bytes, bytearray)):
            raise TypeError("events must be a sequence of CacheEventRecord, not str or bytes")
        if not events:
            return 0
        rows = [_event_row_params(event) for event in events]
        await self._executor.write_tx(lambda conn: conn.executemany(_INSERT_EVENT_SQL, rows))
        return len(rows)

    async def get_metrics_snapshot(
        self,
        *,
        scope: str | None = None,
        window_seconds: int = 86_400,
        bucket_seconds: int = 3_600,
        top_queries: int = 10,
        now: datetime | None = None,
    ) -> cm.CacheMetricsSnapshot:
        """Compute a lock-free WAL-snapshot metrics summary using pure SQL GROUP BY."""
        resolved_now = datetime.now(UTC) if now is None else now
        now_epoch, clean_scope = _epoch_seconds(resolved_now), _validate_scope(scope)
        window_s = _positive_int(window_seconds, "window_seconds")
        bucket_s = _positive_int(bucket_seconds, "bucket_seconds")
        top_n = _positive_int(top_queries, "top_queries")
        ep: _SqlPred = ("1 = 1", ()) if clean_scope is None else ("scope = ?", (clean_scope,))
        ev_w, ev_p = _event_scope_predicate(clean_scope)
        win_args = (*ev_p, now_epoch - window_s, now_epoch)
        win: _SqlPred = (f"{ev_w} AND observed_at BETWEEN ? AND ?", win_args)

        def _read(conn: sqlite3.Connection) -> cm.CacheMetricsSnapshot:
            buckets = _timeline_buckets(conn, win, now_epoch, bucket_s)
            snap, cat_events = _event_summary(conn, win, buckets)
            _populate_storage(conn, ep, now_epoch, cat_events, snap)
            snap.update(
                window_hours=max(1, (window_s + 3599) // 3600),
                timeline=buckets,
                hot_queries=_hot_queries(conn, ep, now_epoch, top_n),
                generated_at=resolved_now,
            )
            return cm.CacheMetricsSnapshot.model_validate(snap)

        return await self._executor.read(_read, snapshot=True)


__all__ = ["SQLiteCacheMetrics"]
