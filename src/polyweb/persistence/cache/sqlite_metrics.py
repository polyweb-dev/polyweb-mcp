"""Synchronous SQLite aggregation, entry browsing, and sweeping for ``polyweb-cache.db``.

All metrics use SQL ``GROUP BY`` queries inside a single ``SQLiteFastExecutor``
hop rather than loading event/cache rows into Python, and cleanup sweeps enforce
strict tenant scoping when triggered from a project route.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Sequence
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
    CacheMetricsSnapshot,
    CacheRetrievalMode,
    CacheTimeBucket,
    CacheVolatilityTier,
    HotQueryStat,
    compute_age_seconds,
)

_SQLITE_IN_CHUNK = 500
_EVENT_RETENTION_DAYS = 30


def _chunks(items: Sequence[str], size: int = _SQLITE_IN_CHUNK) -> Iterator[Sequence[str]]:
    for idx in range(0, len(items), size):
        yield items[idx : idx + size]


def _epoch_to_dt(epoch: int) -> datetime:
    return datetime.fromtimestamp(epoch, tz=UTC)


def _safe_category(raw: str | None) -> CacheVolatilityTier:
    try:
        return CacheVolatilityTier(raw or "")
    except ValueError:
        return CacheVolatilityTier.SEMI_STATIC


def _safe_decimal(raw: Any) -> Decimal:
    if raw is None or raw == "":
        return Decimal("0")
    try:
        value = Decimal(str(raw))
        return value if value.is_finite() and value >= 0 else Decimal("0")
    except ArithmeticError:
        return Decimal("0")


def _decimal_from_real(raw: float) -> Decimal:
    if raw <= 0.0:
        return Decimal("0")
    text = f"{raw:.6f}".rstrip("0").rstrip(".") or "0"
    return _safe_decimal(text)


_INSERT_EVENT_SQL = """
INSERT INTO cache_events (
    project_id, account_id, operation, provider, tier, hit,
    bypass_reason, category, lookup_ms, model_inference_ms,
    upstream_ms, estimated_savings_usd, query_preview, observed_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def _event_row_tuple(event: CacheEventRecord) -> tuple[Any, ...]:
    return (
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
    )


def insert_cache_event_sync(conn: sqlite3.Connection, event: CacheEventRecord) -> None:
    """Persist one cache telemetry event row."""

    conn.execute(_INSERT_EVENT_SQL, _event_row_tuple(event))


def insert_cache_events_batch_sync(
    conn: sqlite3.Connection, events: Sequence[CacheEventRecord]
) -> None:
    """Persist a batch of cache telemetry event rows in one SQLite transaction."""

    if not events:
        return
    conn.executemany(_INSERT_EVENT_SQL, [_event_row_tuple(e) for e in events])


def _scope_clause(project_id: UUID | None, account_id: UUID) -> tuple[str, tuple[str, ...]]:
    if project_id is not None:
        return "project_id = ?", (str(project_id),)
    return "account_id = ?", (str(account_id),)


def _aggregate_events_sql(
    conn: sqlite3.Connection,
    *,
    where_sql: str,
    params: tuple[Any, ...],
    since_epoch: int,
) -> dict[str, Any]:
    """Compute event summary counts, latencies, savings, and breakdowns via SQL GROUP BY."""

    base_params = (*params, since_epoch)
    totals = conn.execute(
        f"""
        SELECT
            COALESCE(SUM(CASE WHEN hit = 1 THEN 1 ELSE 0 END), 0) AS total_hits,
            COALESCE(SUM(CASE WHEN hit = 0 AND tier = 'bypass' THEN 1 ELSE 0 END), 0)
                AS total_bypasses,
            COALESCE(SUM(CASE WHEN hit = 0 AND tier != 'bypass' THEN 1 ELSE 0 END), 0)
                AS total_misses,
            AVG(CASE WHEN hit = 1 THEN lookup_ms END) AS avg_hit_ms,
            AVG(CASE WHEN hit = 0 AND tier != 'bypass' AND upstream_ms IS NOT NULL
                     THEN upstream_ms END) AS avg_miss_ms,
            AVG(MAX(0.0, lookup_ms - model_inference_ms)) AS avg_passthrough_ms,
            COALESCE(SUM(CASE WHEN hit = 1
                              THEN CAST(estimated_savings_usd AS REAL) ELSE 0.0 END), 0.0)
                AS total_savings
        FROM cache_events
        WHERE {where_sql} AND observed_at >= ?
        """,
        base_params,
    ).fetchone()

    hits_by_tier: dict[str, int] = {
        str(r["tier"]): int(r["cnt"])
        for r in conn.execute(
            f"""
            SELECT tier, COUNT(*) AS cnt
            FROM cache_events
            WHERE {where_sql} AND observed_at >= ? AND hit = 1
            GROUP BY tier
            """,
            base_params,
        ).fetchall()
    }
    bypasses_by_reason: dict[str, int] = {
        str(r["reason"]): int(r["cnt"])
        for r in conn.execute(
            f"""
            SELECT COALESCE(bypass_reason, 'policy') AS reason, COUNT(*) AS cnt
            FROM cache_events
            WHERE {where_sql} AND observed_at >= ? AND hit = 0 AND tier = 'bypass'
            GROUP BY reason
            """,
            base_params,
        ).fetchall()
    }
    cat_hits: dict[str, int] = {}
    cat_misses: dict[str, int] = {}
    for row in conn.execute(
        f"""
        SELECT COALESCE(category, 'semi_static') AS cat,
               SUM(CASE WHEN hit = 1 THEN 1 ELSE 0 END) AS hits,
               SUM(CASE WHEN hit = 0 AND tier != 'bypass' THEN 1 ELSE 0 END) AS misses
        FROM cache_events
        WHERE {where_sql} AND observed_at >= ?
        GROUP BY cat
        """,
        base_params,
    ).fetchall():
        cat = str(row["cat"])
        if row["hits"]:
            cat_hits[cat] = int(row["hits"])
        if row["misses"]:
            cat_misses[cat] = int(row["misses"])

    savings_raw = float(totals["total_savings"]) if totals else 0.0
    savings = _decimal_from_real(savings_raw)
    return {
        "total_hits": int(totals["total_hits"]) if totals else 0,
        "total_misses": int(totals["total_misses"]) if totals else 0,
        "total_bypasses": int(totals["total_bypasses"]) if totals else 0,
        "avg_hit_ms": round(float(totals["avg_hit_ms"]), 2)
        if totals and totals["avg_hit_ms"] is not None
        else 0.0,
        "avg_miss_ms": round(float(totals["avg_miss_ms"]), 2)
        if totals and totals["avg_miss_ms"] is not None
        else 0.0,
        "avg_passthrough_ms": round(float(totals["avg_passthrough_ms"]), 2)
        if totals and totals["avg_passthrough_ms"] is not None
        else 0.0,
        "hits_by_tier": hits_by_tier,
        "bypasses_by_reason": bypasses_by_reason,
        "cat_hits": cat_hits,
        "cat_misses": cat_misses,
        "savings": savings,
    }


def _timeline_sql(
    conn: sqlite3.Connection,
    *,
    where_sql: str,
    params: tuple[Any, ...],
    since_epoch: int,
    window_hours: int,
    now: datetime,
) -> list[CacheTimeBucket]:
    bucket_seconds = 3600 if window_hours <= 48 else 86400
    rows = conn.execute(
        f"""
        SELECT
            (observed_at / ?) * ? AS bucket_epoch,
            SUM(CASE WHEN hit = 1 AND tier = 'exact' THEN 1 ELSE 0 END) AS exact_hits,
            SUM(CASE WHEN hit = 1 AND tier = 'semantic' THEN 1 ELSE 0 END) AS semantic_hits,
            SUM(CASE WHEN hit = 1 AND tier = 'bm25' THEN 1 ELSE 0 END) AS bm25_hits,
            SUM(CASE WHEN hit = 1 AND tier = 'hybrid' THEN 1 ELSE 0 END) AS hybrid_hits,
            SUM(CASE WHEN hit = 1 AND tier = 'url' THEN 1 ELSE 0 END) AS url_hits,
            SUM(CASE WHEN hit = 0 AND tier != 'bypass' THEN 1 ELSE 0 END) AS misses,
            SUM(CASE WHEN hit = 0 AND tier = 'bypass' THEN 1 ELSE 0 END) AS bypasses,
            COALESCE(SUM(CASE WHEN hit = 1
                              THEN CAST(estimated_savings_usd AS REAL) ELSE 0.0 END), 0.0)
                AS savings_usd
        FROM cache_events
        WHERE {where_sql} AND observed_at >= ?
        GROUP BY bucket_epoch
        ORDER BY bucket_epoch ASC
        """,
        (bucket_seconds, bucket_seconds, *params, since_epoch),
    ).fetchall()
    out: list[CacheTimeBucket] = []
    for row in rows:
        exact = int(row["exact_hits"] or 0)
        semantic = int(row["semantic_hits"] or 0)
        bm25 = int(row["bm25_hits"] or 0)
        hybrid = int(row["hybrid_hits"] or 0)
        url = int(row["url_hits"] or 0)
        misses = int(row["misses"] or 0)
        bypasses = int(row["bypasses"] or 0)
        hits = exact + semantic + bm25 + hybrid + url
        denom = hits + misses
        sav = float(row["savings_usd"] or 0.0)
        out.append(
            CacheTimeBucket(
                bucket_start=_epoch_to_dt(int(row["bucket_epoch"])),
                exact_hits=exact,
                semantic_hits=semantic,
                bm25_hits=bm25,
                hybrid_hits=hybrid,
                url_hits=url,
                misses=misses,
                bypasses=bypasses,
                hit_rate=round(hits / denom, 4) if denom > 0 else 0.0,
                savings_usd=_decimal_from_real(sav),
            )
        )
    if not out:
        out.append(CacheTimeBucket(bucket_start=now.replace(minute=0, second=0, microsecond=0)))
    return out


def _storage_breakdown_sql(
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
            SELECT
                COALESCE(category, 'semi_static') AS cat,
                COUNT(*) AS entries,
                COALESCE(SUM(CASE WHEN pinned != 0 THEN 1 ELSE 0 END), 0) AS pinned_entries,
                COALESCE(SUM(payload_bytes), 0) AS total_bytes,
                COALESCE(SUM(MAX(0, expires_at - created_at)), 0) AS ttl_sum,
                COALESCE(SUM(hit_count), 0) AS total_hits,
                COALESCE(SUM(CASE WHEN hit_count >= 2 THEN hit_count ELSE 0 END), 0)
                    AS multi_hits,
                COALESCE(SUM(CASE WHEN hit_count <= 1 THEN 1 ELSE 0 END), 0)
                    AS one_hit_cnt
            FROM {table}
            WHERE {where_sql} AND expires_at > ?
            GROUP BY cat
            """,
            (*params, now_epoch),
        ).fetchall()
        for row in rows:
            cnt = int(row["entries"] or 0)
            pbytes = int(row["total_bytes"] or 0)
            total_entries += cnt
            total_bytes += pbytes
            all_entry_hits += int(row["total_hits"] or 0)
            multi_hit_hits += int(row["multi_hits"] or 0)
            one_hit_entries += int(row["one_hit_cnt"] or 0)
            cat = str(row["cat"])
            bucket = cat_store.setdefault(
                cat, {"entries": 0, "pinned": 0, "bytes": 0, "ttl_sum": 0}
            )
            bucket["entries"] += cnt
            bucket["pinned"] += int(row["pinned_entries"] or 0)
            bucket["bytes"] += pbytes
            bucket["ttl_sum"] += int(row["ttl_sum"] or 0)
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
    agg = _aggregate_events_sql(conn, where_sql=where_sql, params=params, since_epoch=since_epoch)
    cat_store, total_entries, total_bytes, head_share, tail_ratio = _storage_breakdown_sql(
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
    avg_hit = agg["avg_hit_ms"]
    avg_miss = agg["avg_miss_ms"]
    avg_pt = agg["avg_passthrough_ms"]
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
        timeline=_timeline_sql(
            conn,
            where_sql=where_sql,
            params=params,
            since_epoch=since_epoch,
            window_hours=window_hours,
            now=now,
        ),
        hot_queries=_hot_queries_sync(
            conn, where_sql=where_sql, params=params, now_epoch=now_epoch
        ),
        active_backend=active_backend,
        active_retrieval_mode=active_retrieval_mode,
        embedding_fingerprint=embedding_fingerprint,
        generated_at=now,
    )


def _entry_select_parts(
    pred: str, params: list[Any], kind: str | None
) -> tuple[list[str], list[Any]]:
    tables = (
        ("search", "exact_search_cache", "raw_query"),
        ("fetch", "document_fetch_cache", "canonical_url"),
    )
    queries: list[str] = []
    q_params: list[Any] = []
    for item_kind, table, label_col in tables:
        if kind not in (None, item_kind):
            continue
        queries.append(
            f"""
            SELECT cache_key AS entry_id, '{item_kind}' AS kind, scope, provider,
                   {label_col} AS label, category, sub_category, pinned, hit_count,
                   payload_bytes, created_at, expires_at, last_accessed_at
            FROM {table} WHERE {pred}
            """
        )
        q_params.extend(params)
    return queries, q_params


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
    clauses = [where_sql, "expires_at > ?"]
    params: list[Any] = [*base_params, int(now.timestamp())]
    if category is not None:
        clauses.append("category = ?")
        params.append(category.value)
    if pinned_only:
        clauses.append("pinned = 1")
    queries, q_params = _entry_select_parts(" AND ".join(clauses), params, kind)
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
    freed = 0
    for chunk in _chunks(keys):
        placeholders = ",".join("?" for _ in chunk)
        row = conn.execute(
            "SELECT COALESCE(SUM(payload_bytes), 0) AS total "
            f"FROM exact_search_cache WHERE cache_key IN ({placeholders})",
            chunk,
        ).fetchone()
        freed += int(row["total"]) if row is not None else 0
        conn.execute(f"DELETE FROM exact_search_cache WHERE cache_key IN ({placeholders})", chunk)
        conn.execute(f"DELETE FROM exact_search_fts WHERE cache_key IN ({placeholders})", chunk)
        conn.execute(f"DELETE FROM semantic_vectors WHERE exact_key IN ({placeholders})", chunk)
    return freed


def _delete_doc_keys_sync(conn: sqlite3.Connection, keys: list[str]) -> int:
    if not keys:
        return 0
    freed = 0
    for chunk in _chunks(keys):
        placeholders = ",".join("?" for _ in chunk)
        row = conn.execute(
            "SELECT COALESCE(SUM(payload_bytes), 0) AS total "
            f"FROM document_fetch_cache WHERE cache_key IN ({placeholders})",
            chunk,
        ).fetchone()
        freed += int(row["total"]) if row is not None else 0
        conn.execute(f"DELETE FROM document_fetch_cache WHERE cache_key IN ({placeholders})", chunk)
    return freed


def _sweep_tenant_filter(
    project_id: UUID | None, account_id: UUID | None
) -> tuple[str, tuple[Any, ...]]:
    clauses: list[str] = []
    params: list[Any] = []
    if project_id is not None:
        clauses.append("project_id = ?")
        params.append(str(project_id))
    if account_id is not None:
        clauses.append("account_id = ?")
        params.append(str(account_id))
    return (" AND ".join(clauses) if clauses else "1 = 1"), tuple(params)


def sweep_cache_sync(
    conn: sqlite3.Connection,
    *,
    now: datetime,
    max_cache_bytes: int,
    max_entries: int,
    project_id: UUID | None = None,
    account_id: UUID | None = None,
    batch_size: int = 500,
) -> tuple[CacheCleanupResult, list[str]]:
    """Bounded expired + value-aware capacity eviction sweep (strictly tenant-scoped when set)."""

    now_epoch = int(now.timestamp())
    tenant_sql, tenant_params = _sweep_tenant_filter(project_id, account_id)

    expired_exact = [
        str(r["cache_key"])
        for r in conn.execute(
            f"SELECT cache_key FROM exact_search_cache "
            f"WHERE {tenant_sql} AND expires_at <= ? LIMIT ?",
            (*tenant_params, now_epoch, batch_size),
        ).fetchall()
    ]
    expired_docs = [
        str(r["cache_key"])
        for r in conn.execute(
            f"SELECT cache_key FROM document_fetch_cache "
            f"WHERE {tenant_sql} AND expires_at <= ? LIMIT ?",
            (*tenant_params, now_epoch, batch_size),
        ).fetchall()
    ]
    freed_bytes = _delete_exact_keys_sync(conn, expired_exact) + _delete_doc_keys_sync(
        conn, expired_docs
    )
    expired_removed = len(expired_exact) + len(expired_docs)
    removed_exact_keys = list(expired_exact)

    # Prune aged cache_events rows so telemetry storage stays bounded over time.
    event_cutoff = int((now - timedelta(days=_EVENT_RETENTION_DAYS)).timestamp())
    conn.execute(
        f"DELETE FROM cache_events WHERE {tenant_sql} AND observed_at < ?",
        (*tenant_params, event_cutoff),
    )
    # On global sweeps, also prune any orphaned SQLite vector rows whose L1 entry is gone.
    if project_id is None and account_id is None:
        conn.execute(
            "DELETE FROM semantic_vectors "
            "WHERE exact_key NOT IN (SELECT cache_key FROM exact_search_cache)"
        )

    totals = conn.execute(
        f"""
        SELECT
            (SELECT COUNT(*) FROM exact_search_cache WHERE {tenant_sql})
            + (SELECT COUNT(*) FROM document_fetch_cache WHERE {tenant_sql}) AS entries,
            (SELECT COALESCE(SUM(payload_bytes), 0) FROM exact_search_cache WHERE {tenant_sql})
            + (SELECT COALESCE(SUM(payload_bytes), 0)
               FROM document_fetch_cache WHERE {tenant_sql}) AS total_bytes
        """,
        (*tenant_params, *tenant_params, *tenant_params, *tenant_params),
    ).fetchone()
    remaining_entries = int(totals["entries"]) if totals else 0
    remaining_bytes = int(totals["total_bytes"]) if totals else 0
    evicted_removed = 0
    if remaining_entries > max_entries or remaining_bytes > max_cache_bytes:
        over_count = max(1, remaining_entries - max_entries)
        evict_limit = min(batch_size, max(over_count, 100))
        victims = conn.execute(
            f"""
            SELECT cache_key, 'search' AS kind, hit_count, last_accessed_at, payload_bytes
            FROM exact_search_cache WHERE {tenant_sql} AND pinned = 0
            UNION ALL
            SELECT cache_key, 'fetch' AS kind, hit_count, last_accessed_at, payload_bytes
            FROM document_fetch_cache WHERE {tenant_sql} AND pinned = 0
            ORDER BY hit_count ASC, last_accessed_at ASC
            LIMIT ?
            """,
            (*tenant_params, *tenant_params, evict_limit),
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
    "insert_cache_events_batch_sync",
    "list_entries_sync",
    "sweep_cache_sync",
]
