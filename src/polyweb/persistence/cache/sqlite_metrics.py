"""Synchronous SQLite aggregation, entry browsing, and sweeping for ``polyweb-cache.db``.

Each function operates inside a single ``SQLiteFastExecutor`` hop so metrics,
entry inspection, and bounded cleanup stay deterministic and fast.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from polyweb.models.cache import (
    CacheBackendKind,
    CacheCategoryStats,
    CacheCleanupResult,
    CacheEntrySummary,
    CacheEventRecord,
    CacheHitTier,
    CacheMetricsSnapshot,
    CacheRetrievalMode,
    CacheTimeBucket,
    CacheVolatilityTier,
    HotQueryStat,
    compute_age_seconds,
)


def _epoch_to_dt(epoch: int) -> datetime:
    return datetime.fromtimestamp(epoch, tz=UTC)


def _safe_category(raw: str | None) -> CacheVolatilityTier:
    try:
        return CacheVolatilityTier(raw or "")
    except ValueError:
        return CacheVolatilityTier.SEMI_STATIC


def _safe_decimal(raw: str | None) -> Decimal:
    if not raw:
        return Decimal("0")
    try:
        value = Decimal(raw)
        return value if value.is_finite() and value >= 0 else Decimal("0")
    except ArithmeticError:
        return Decimal("0")


def insert_cache_event_sync(conn: sqlite3.Connection, event: CacheEventRecord) -> None:
    """Persist one cache telemetry event row."""

    conn.execute(
        """
        INSERT INTO cache_events (
            project_id, account_id, operation, provider, tier, hit,
            bypass_reason, category, lookup_ms, model_inference_ms,
            upstream_ms, estimated_savings_usd, query_preview, observed_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            str(event.project_id),
            str(event.account_id),
            event.operation,
            event.provider,
            event.tier.value,
            1 if event.hit else 0,
            event.bypass_reason,
            event.category.value if event.category is not None else None,
            event.lookup_ms,
            event.model_inference_ms,
            event.upstream_ms,
            str(event.estimated_savings_usd),
            event.query_preview[:160] if event.query_preview else None,
            int(event.observed_at.timestamp()),
        ),
    )


def _scope_clause(project_id: UUID | None, account_id: UUID) -> tuple[str, tuple[str, ...]]:
    if project_id is not None:
        return "project_id = ?", (str(project_id),)
    return "account_id = ?", (str(account_id),)


def _aggregate_events_sync(
    conn: sqlite3.Connection,
    *,
    where_sql: str,
    params: tuple[Any, ...],
    since_epoch: int,
) -> dict[str, Any]:
    rows = conn.execute(
        f"""
        SELECT tier, hit, bypass_reason, category, lookup_ms, model_inference_ms,
               upstream_ms, estimated_savings_usd, observed_at
        FROM cache_events
        WHERE {where_sql} AND observed_at >= ?
        ORDER BY observed_at ASC
        """,
        (*params, since_epoch),
    ).fetchall()
    hits_by_tier: dict[str, int] = {}
    bypasses_by_reason: dict[str, int] = {}
    cat_hits: dict[str, int] = {}
    cat_misses: dict[str, int] = {}
    savings = Decimal("0")
    total_hits = 0
    total_misses = 0
    total_bypasses = 0
    hit_latencies: list[float] = []
    miss_latencies: list[float] = []
    passthrough_latencies: list[float] = []
    for row in rows:
        tier = str(row["tier"])
        cat = str(row["category"] or CacheVolatilityTier.SEMI_STATIC.value)
        lookup_ms = float(row["lookup_ms"] or 0.0)
        infer_ms = float(row["model_inference_ms"] or 0.0)
        passthrough_latencies.append(max(0.0, lookup_ms - infer_ms))
        if row["hit"]:
            total_hits += 1
            hits_by_tier[tier] = hits_by_tier.get(tier, 0) + 1
            cat_hits[cat] = cat_hits.get(cat, 0) + 1
            hit_latencies.append(lookup_ms)
            savings += _safe_decimal(row["estimated_savings_usd"])
        elif tier == CacheHitTier.BYPASS.value:
            total_bypasses += 1
            reason = str(row["bypass_reason"] or "policy")
            bypasses_by_reason[reason] = bypasses_by_reason.get(reason, 0) + 1
        else:
            total_misses += 1
            cat_misses[cat] = cat_misses.get(cat, 0) + 1
            if row["upstream_ms"] is not None:
                miss_latencies.append(float(row["upstream_ms"]))
    return {
        "rows": rows,
        "total_hits": total_hits,
        "total_misses": total_misses,
        "total_bypasses": total_bypasses,
        "hits_by_tier": hits_by_tier,
        "bypasses_by_reason": bypasses_by_reason,
        "cat_hits": cat_hits,
        "cat_misses": cat_misses,
        "savings": savings,
        "hit_latencies": hit_latencies,
        "miss_latencies": miss_latencies,
        "passthrough_latencies": passthrough_latencies,
    }


def _build_timeline(
    rows: list[sqlite3.Row], *, window_hours: int, now: datetime
) -> list[CacheTimeBucket]:
    bucket_seconds = 3600 if window_hours <= 48 else 86400
    buckets: dict[int, dict[str, Any]] = {}
    for row in rows:
        obs = int(row["observed_at"])
        key = (obs // bucket_seconds) * bucket_seconds
        entry = buckets.setdefault(
            key,
            {
                "exact": 0,
                "semantic": 0,
                "bm25": 0,
                "hybrid": 0,
                "url": 0,
                "misses": 0,
                "bypasses": 0,
                "savings": Decimal("0"),
            },
        )
        tier = str(row["tier"])
        if row["hit"]:
            if tier in entry:
                entry[tier] += 1
            entry["savings"] += _safe_decimal(row["estimated_savings_usd"])
        elif tier == CacheHitTier.BYPASS.value:
            entry["bypasses"] += 1
        else:
            entry["misses"] += 1
    out: list[CacheTimeBucket] = []
    for bucket_epoch in sorted(buckets):
        data = buckets[bucket_epoch]
        hits = data["exact"] + data["semantic"] + data["bm25"] + data["hybrid"] + data["url"]
        denom = hits + data["misses"]
        out.append(
            CacheTimeBucket(
                bucket_start=_epoch_to_dt(bucket_epoch),
                exact_hits=data["exact"],
                semantic_hits=data["semantic"],
                bm25_hits=data["bm25"],
                hybrid_hits=data["hybrid"],
                url_hits=data["url"],
                misses=data["misses"],
                bypasses=data["bypasses"],
                hit_rate=round(hits / denom, 4) if denom > 0 else 0.0,
                savings_usd=data["savings"],
            )
        )
    if not out:
        out.append(CacheTimeBucket(bucket_start=now.replace(minute=0, second=0, microsecond=0)))
    return out


def _storage_breakdown_sync(
    conn: sqlite3.Connection,
    *,
    where_sql: str,
    params: tuple[Any, ...],
    now_epoch: int,
) -> tuple[dict[str, dict[str, int]], int, int, float, float]:
    cat_store: dict[str, dict[str, int]] = {}
    total_entries = 0
    total_bytes = 0
    multi_hit_hits = 0
    all_entry_hits = 0
    one_hit_entries = 0
    for table in ("exact_search_cache", "document_fetch_cache"):
        rows = conn.execute(
            f"""
            SELECT category, pinned, payload_bytes, hit_count, (expires_at - created_at) AS ttl_s
            FROM {table}
            WHERE {where_sql} AND expires_at > ?
            """,
            (*params, now_epoch),
        ).fetchall()
        for row in rows:
            total_entries += 1
            pbytes = int(row["payload_bytes"])
            hits = int(row["hit_count"])
            total_bytes += pbytes
            all_entry_hits += hits
            if hits >= 2:
                multi_hit_hits += hits
            elif hits <= 1:
                one_hit_entries += 1
            cat = str(row["category"] or CacheVolatilityTier.SEMI_STATIC.value)
            bucket = cat_store.setdefault(
                cat, {"entries": 0, "pinned": 0, "bytes": 0, "ttl_sum": 0}
            )
            bucket["entries"] += 1
            bucket["pinned"] += 1 if row["pinned"] else 0
            bucket["bytes"] += pbytes
            bucket["ttl_sum"] += max(0, int(row["ttl_s"] or 0))
    head_share = round(multi_hit_hits / all_entry_hits, 4) if all_entry_hits > 0 else 0.0
    tail_ratio = round(one_hit_entries / total_entries, 4) if total_entries > 0 else 0.0
    return cat_store, total_entries, total_bytes, head_share, tail_ratio


def _hot_queries_sync(
    conn: sqlite3.Connection,
    *,
    where_sql: str,
    params: tuple[Any, ...],
    now_epoch: int,
    limit: int = 10,
) -> list[HotQueryStat]:
    rows = conn.execute(
        f"""
        SELECT 'search' AS kind, raw_query AS label, provider, category, hit_count,
               pinned, estimated_unit_cost_usd, last_accessed_at
        FROM exact_search_cache
        WHERE {where_sql} AND expires_at > ?
        UNION ALL
        SELECT 'fetch' AS kind, canonical_url AS label, provider, category, hit_count,
               pinned, estimated_unit_cost_usd, last_accessed_at
        FROM document_fetch_cache
        WHERE {where_sql} AND expires_at > ?
        ORDER BY hit_count DESC, last_accessed_at DESC
        LIMIT ?
        """,
        (*params, now_epoch, *params, now_epoch, limit),
    ).fetchall()
    return [
        HotQueryStat(
            label=str(row["label"]),
            kind=str(row["kind"]),
            provider=str(row["provider"]),
            category=_safe_category(row["category"]),
            hit_count=int(row["hit_count"]),
            pinned=bool(row["pinned"]),
            estimated_savings_usd=_safe_decimal(row["estimated_unit_cost_usd"])
            * Decimal(int(row["hit_count"])),
            last_accessed_at=_epoch_to_dt(int(row["last_accessed_at"])),
        )
        for row in rows
    ]


def collect_metrics_sync(
    conn: sqlite3.Connection,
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
    """Build one complete project or system cache metrics snapshot."""

    where_sql, params = _scope_clause(project_id, account_id)
    now_epoch = int(now.timestamp())
    since_epoch = int((now - timedelta(hours=window_hours)).timestamp())
    agg = _aggregate_events_sync(conn, where_sql=where_sql, params=params, since_epoch=since_epoch)
    cat_store, total_entries, total_bytes, head_share, tail_ratio = _storage_breakdown_sync(
        conn, where_sql=where_sql, params=params, now_epoch=now_epoch
    )
    categories: list[CacheCategoryStats] = []
    for tier in CacheVolatilityTier:
        key = tier.value
        st = cat_store.get(key, {"entries": 0, "pinned": 0, "bytes": 0, "ttl_sum": 0})
        hits = agg["cat_hits"].get(key, 0)
        misses = agg["cat_misses"].get(key, 0)
        denom = hits + misses
        categories.append(
            CacheCategoryStats(
                category=tier,
                entries=st["entries"],
                pinned_entries=st["pinned"],
                payload_bytes=st["bytes"],
                hits=hits,
                misses=misses,
                hit_rate=round(hits / denom, 4) if denom > 0 else 0.0,
                avg_ttl_seconds=(st["ttl_sum"] // st["entries"]) if st["entries"] > 0 else 0,
            )
        )
    total_hits = agg["total_hits"]
    total_misses = agg["total_misses"]
    total_bypasses = agg["total_bypasses"]
    total_lookups = total_hits + total_misses + total_bypasses
    cacheable_lookups = total_hits + total_misses
    hit_lats = agg["hit_latencies"]
    miss_lats = agg["miss_latencies"]
    pt_lats = agg["passthrough_latencies"]
    avg_hit = round(sum(hit_lats) / len(hit_lats), 2) if hit_lats else 0.0
    avg_miss = round(sum(miss_lats) / len(miss_lats), 2) if miss_lats else 0.0
    avg_pt = round(sum(pt_lats) / len(pt_lats), 2) if pt_lats else 0.0
    speedup = round(avg_miss / avg_hit, 1) if avg_hit > 0 and avg_miss > 0 else None
    return CacheMetricsSnapshot(
        window_hours=window_hours,
        total_lookups=total_lookups,
        total_hits=total_hits,
        total_misses=total_misses,
        total_bypasses=total_bypasses,
        hit_rate=round(total_hits / cacheable_lookups, 4) if cacheable_lookups > 0 else 0.0,
        hits_by_tier=agg["hits_by_tier"],
        bypasses_by_reason=agg["bypasses_by_reason"],
        estimated_savings_usd=agg["savings"],
        quota_calls_avoided=total_hits,
        avg_hit_latency_ms=avg_hit,
        avg_miss_latency_ms=avg_miss,
        avg_passthrough_ms=avg_pt,
        speedup_factor=speedup,
        storage_entries=total_entries,
        storage_bytes=total_bytes,
        max_cache_bytes=max_cache_bytes,
        max_entries=max_entries,
        head_hit_share=head_share,
        one_hit_tail_ratio=tail_ratio,
        categories=categories,
        timeline=_build_timeline(agg["rows"], window_hours=window_hours, now=now),
        hot_queries=_hot_queries_sync(
            conn, where_sql=where_sql, params=params, now_epoch=now_epoch
        ),
        active_backend=active_backend,
        active_retrieval_mode=active_retrieval_mode,
        embedding_fingerprint=embedding_fingerprint,
        generated_at=now,
    )


def list_entries_sync(
    conn: sqlite3.Connection,
    *,
    project_id: UUID | None,
    account_id: UUID,
    category: CacheVolatilityTier | None,
    kind: str | None,
    pinned_only: bool,
    limit: int,
    now: datetime,
) -> list[CacheEntrySummary]:
    """List active cached search and fetch entries ordered by hit count & recency."""

    where_sql, base_params = _scope_clause(project_id, account_id)
    now_epoch = int(now.timestamp())
    clauses = [where_sql, "expires_at > ?"]
    params: list[Any] = [*base_params, now_epoch]
    if category is not None:
        clauses.append("category = ?")
        params.append(category.value)
    if pinned_only:
        clauses.append("pinned = 1")
    pred = " AND ".join(clauses)
    queries: list[str] = []
    q_params: list[Any] = []
    if kind in (None, "search"):
        queries.append(
            f"""
            SELECT cache_key AS entry_id, 'search' AS kind, scope, provider,
                   raw_query AS label, category, sub_category, pinned, hit_count,
                   payload_bytes, created_at, expires_at, last_accessed_at
            FROM exact_search_cache WHERE {pred}
            """
        )
        q_params.extend(params)
    if kind in (None, "fetch"):
        queries.append(
            f"""
            SELECT cache_key AS entry_id, 'fetch' AS kind, scope, provider,
                   canonical_url AS label, category, sub_category, pinned, hit_count,
                   payload_bytes, created_at, expires_at, last_accessed_at
            FROM document_fetch_cache WHERE {pred}
            """
        )
        q_params.extend(params)
    if not queries:
        return []
    union_sql = " UNION ALL ".join(queries)
    rows = conn.execute(
        f"{union_sql} ORDER BY pinned DESC, hit_count DESC, last_accessed_at DESC LIMIT ?",
        (*q_params, max(1, min(limit, 200))),
    ).fetchall()
    return [
        CacheEntrySummary(
            entry_id=str(row["entry_id"]),
            kind=str(row["kind"]),
            scope=str(row["scope"]),
            provider=str(row["provider"]),
            label=str(row["label"]),
            category=_safe_category(row["category"]),
            sub_category=row["sub_category"],
            pinned=bool(row["pinned"]),
            hit_count=int(row["hit_count"]),
            payload_bytes=int(row["payload_bytes"]),
            created_at=_epoch_to_dt(int(row["created_at"])),
            expires_at=_epoch_to_dt(int(row["expires_at"])),
            last_accessed_at=_epoch_to_dt(int(row["last_accessed_at"])),
            age_seconds=compute_age_seconds(_epoch_to_dt(int(row["created_at"])), now),
        )
        for row in rows
    ]


def _delete_exact_keys_sync(conn: sqlite3.Connection, keys: list[str]) -> int:
    if not keys:
        return 0
    placeholders = ",".join("?" for _ in keys)
    row = conn.execute(
        "SELECT COALESCE(SUM(payload_bytes), 0) AS total "
        f"FROM exact_search_cache WHERE cache_key IN ({placeholders})",
        keys,
    ).fetchone()
    freed = int(row["total"]) if row is not None else 0
    conn.execute(f"DELETE FROM exact_search_cache WHERE cache_key IN ({placeholders})", keys)
    conn.execute(f"DELETE FROM exact_search_fts WHERE cache_key IN ({placeholders})", keys)
    conn.execute(f"DELETE FROM semantic_vectors WHERE exact_key IN ({placeholders})", keys)
    return freed


def _delete_doc_keys_sync(conn: sqlite3.Connection, keys: list[str]) -> int:
    if not keys:
        return 0
    placeholders = ",".join("?" for _ in keys)
    row = conn.execute(
        "SELECT COALESCE(SUM(payload_bytes), 0) AS total "
        f"FROM document_fetch_cache WHERE cache_key IN ({placeholders})",
        keys,
    ).fetchone()
    freed = int(row["total"]) if row is not None else 0
    conn.execute(f"DELETE FROM document_fetch_cache WHERE cache_key IN ({placeholders})", keys)
    return freed


def sweep_cache_sync(
    conn: sqlite3.Connection,
    *,
    now: datetime,
    max_cache_bytes: int,
    max_entries: int,
    batch_size: int = 500,
) -> tuple[CacheCleanupResult, list[str]]:
    """Bounded expired + value-aware capacity eviction sweep (protects pinned & head entries)."""

    now_epoch = int(now.timestamp())
    expired_exact = [
        str(r["cache_key"])
        for r in conn.execute(
            "SELECT cache_key FROM exact_search_cache WHERE expires_at <= ? LIMIT ?",
            (now_epoch, batch_size),
        ).fetchall()
    ]
    expired_docs = [
        str(r["cache_key"])
        for r in conn.execute(
            "SELECT cache_key FROM document_fetch_cache WHERE expires_at <= ? LIMIT ?",
            (now_epoch, batch_size),
        ).fetchall()
    ]
    freed_bytes = _delete_exact_keys_sync(conn, expired_exact) + _delete_doc_keys_sync(
        conn, expired_docs
    )
    expired_removed = len(expired_exact) + len(expired_docs)
    removed_exact_keys = list(expired_exact)

    # Check remaining size/count and perform value-aware eviction of unpinned
    # cold tail entries (hit_count ASC, last_accessed_at ASC) if over budget.
    totals = conn.execute(
        """
        SELECT
            (SELECT COUNT(*) FROM exact_search_cache)
            + (SELECT COUNT(*) FROM document_fetch_cache) AS entries,
            (SELECT COALESCE(SUM(payload_bytes), 0) FROM exact_search_cache)
            + (SELECT COALESCE(SUM(payload_bytes), 0) FROM document_fetch_cache) AS total_bytes
        """
    ).fetchone()
    remaining_entries = int(totals["entries"]) if totals else 0
    remaining_bytes = int(totals["total_bytes"]) if totals else 0
    evicted_removed = 0
    if remaining_entries > max_entries or remaining_bytes > max_cache_bytes:
        over_count = max(1, remaining_entries - max_entries)
        evict_limit = min(batch_size, max(over_count, 100))
        victims = conn.execute(
            """
            SELECT cache_key, 'search' AS kind, hit_count, last_accessed_at, payload_bytes
            FROM exact_search_cache WHERE pinned = 0
            UNION ALL
            SELECT cache_key, 'fetch' AS kind, hit_count, last_accessed_at, payload_bytes
            FROM document_fetch_cache WHERE pinned = 0
            ORDER BY hit_count ASC, last_accessed_at ASC
            LIMIT ?
            """,
            (evict_limit,),
        ).fetchall()
        evict_exact: list[str] = []
        evict_docs: list[str] = []
        for victim in victims:
            if remaining_entries <= max_entries and remaining_bytes <= max_cache_bytes:
                break
            if victim["kind"] == "search":
                evict_exact.append(str(victim["cache_key"]))
            else:
                evict_docs.append(str(victim["cache_key"]))
            remaining_entries -= 1
            remaining_bytes -= int(victim["payload_bytes"])
        freed_bytes += _delete_exact_keys_sync(conn, evict_exact) + _delete_doc_keys_sync(
            conn, evict_docs
        )
        evicted_removed = len(evict_exact) + len(evict_docs)
        removed_exact_keys.extend(evict_exact)

    result = CacheCleanupResult(
        expired_removed=expired_removed,
        evicted_removed=evicted_removed,
        freed_bytes=freed_bytes,
        remaining_entries=max(0, remaining_entries),
        remaining_bytes=max(0, remaining_bytes),
        ran_at=now,
    )
    return result, removed_exact_keys


__all__ = [
    "collect_metrics_sync",
    "insert_cache_event_sync",
    "list_entries_sync",
    "sweep_cache_sync",
]
