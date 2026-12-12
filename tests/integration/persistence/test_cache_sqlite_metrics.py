"""Real-SQLite integration tests for batch event ingestion and SQL GROUP BY cache metrics."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

from polyweb.models import cache as cm
from polyweb.persistence.cache import CacheMetricsStore, SQLiteCacheMetrics, SQLiteCacheStore

BASE_NOW = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
HT, VT = cm.CacheHitTier, cm.CacheVolatilityTier
_KEYS = {
    "cat": "category",
    "ms": "lookup_ms",
    "inf": "model_inference_ms",
    "up": "upstream_ms",
    "prev": "query_preview",
}


class _Tenant:
    """Compact factory for tenant-scoped entries and events."""

    def __init__(self, *, acct: UUID | None = None, two_part: bool = False) -> None:
        self.acct, self.proj = acct or uuid4(), uuid4()
        self.scope = f"project:{self.proj}" if two_part else f"project:{self.acct}:{self.proj}"

    def entry(self, kind: str, key: str, label: str | None = None, **kw: Any) -> Any:
        ts = BASE_NOW - timedelta(seconds=60)
        ttl = int(kw.pop("ttl", 300 if kind == "exact" else 600))
        cost = Decimal(str(kw.pop("cost", "0.005" if kind == "exact" else "0.002")))
        data = {
            "cache_key": key,
            "scope": kw.pop("scope", self.scope),
            "project_id": self.proj,
            "account_id": self.acct,
            "payload_json": '{"ok":true}',
            "payload_bytes": 11,
            "created_at": ts,
            "expires_at": ts + timedelta(seconds=ttl),
            "last_accessed_at": kw.pop("accessed", ts),
            "estimated_unit_cost_usd": cost,
            **kw,
        }
        if kind == "doc":
            url = label or f"https://example.com/{key}"
            return cm.DocumentCacheEntry(
                **data, provider="firecrawl", canonical_url=url, extraction_profile_hash="ep-1"
            )
        q = label or f"query {key}"
        return cm.ExactCacheEntry(
            **data,
            operation="search",
            provider="exa",
            normalized_query=q.lower(),
            raw_query=q,
            context_hash="ctx-1",
            cached_limit=10,
        )

    def ev(self, tier: cm.CacheHitTier, hit: bool, dt: int = -30, **kw: Any) -> cm.CacheEventRecord:
        mapped = {_KEYS.get(k, k): v for k, v in kw.items()}
        return cm.CacheEventRecord(
            project_id=self.proj,
            account_id=self.acct,
            operation="fetch" if tier is HT.URL else "search",
            provider=None if tier is HT.URL else "exa",
            tier=tier,
            hit=hit,
            estimated_savings_usd=Decimal(str(mapped.pop("usd", "0"))),
            observed_at=BASE_NOW + timedelta(seconds=dt),
            **mapped,
        )


@asynccontextmanager
async def _open_store(db_path: Path) -> AsyncIterator[SQLiteCacheStore]:
    store = SQLiteCacheStore(db_path)
    try:
        yield store
    finally:
        await store.aclose()


def _sql(db_path: Path, stmt: str) -> Any:
    with closing(sqlite3.connect(db_path)) as conn:
        row = conn.execute(stmt).fetchone()
        conn.commit()
        return row


async def test_empty_snapshot_noop_batch_and_lock_free_reads(tmp_path: Path) -> None:
    db_path = tmp_path / "empty.db"
    async with _open_store(db_path) as store:
        assert isinstance(store, CacheMetricsStore)
        assert isinstance(store.metrics, (SQLiteCacheMetrics, CacheMetricsStore))
        with closing(sqlite3.connect(db_path, isolation_level=None)) as ext:
            ext.execute("BEGIN IMMEDIATE")
            try:
                assert await asyncio.wait_for(store.record_events_batch([]), 0.5) == 0
                snap = await asyncio.wait_for(
                    store.get_metrics_snapshot(now=BASE_NOW, bucket_seconds=900), 0.5
                )
                wall = await asyncio.wait_for(store.get_metrics_snapshot(), 0.5)
            finally:
                ext.execute("ROLLBACK")
        assert (snap.window_hours, snap.total_lookups, snap.hit_rate) == (24, 0, 0.0)
        assert snap.hits_by_tier == {} and snap.bypasses_by_reason == {}
        assert snap.estimated_savings_usd == Decimal("0") and snap.speedup_factor is None
        assert snap.storage_entries == 0 and snap.storage_bytes == 0 and snap.hot_queries == []
        assert len(snap.categories) == 4 and all(c.entries == 0 for c in snap.categories)
        assert len(snap.timeline) == 1 and snap.timeline[0].bucket_start == BASE_NOW
        assert snap.generated_at == BASE_NOW and wall.generated_at.tzinfo is not None


async def test_batch_events_sql_groupby_snapshot_buckets_and_window_bounds(tmp_path: Path) -> None:
    db_path = tmp_path / "metrics.db"
    t = _Tenant()
    async with _open_store(db_path) as store:
        for e in (
            t.entry("exact", "k-ev", category=VT.EVERGREEN, pinned=True, ttl=600, hit_count=3),
            t.entry("exact", "k-dyn", category=VT.DYNAMIC, ttl=300, hit_count=1),
            t.entry("exact", "k-exp", ttl=10),
            t.entry("exact", "k-bad", ttl=300, hit_count=1),
        ):
            await store.put_exact(e)
        await store.put_document(t.entry("doc", "d-url", category=VT.SEMI_STATIC, ttl=900))
        _sql(
            db_path,
            "UPDATE exact_search_cache SET category='bogus', estimated_unit_cost_usd='bad' "
            "WHERE cache_key='k-bad'",
        )
        ev = t.ev
        events = [
            ev(HT.EXACT, True, -7201),
            ev(HT.EXACT, True, 1),
            ev(HT.EXACT, True, -7200, cat=VT.EVERGREEN, ms=4.0, usd="0.005", prev="q" * 200),
            ev(HT.SEMANTIC, True, -6600, cat=VT.EVERGREEN, ms=12.0, inf=8.0, usd="0.0025"),
            ev(HT.BM25, True, -1800, cat=VT.DYNAMIC, ms=6.0, usd="0.001"),
            ev(HT.HYBRID, True, -1740, cat=VT.DYNAMIC, ms=10.0, inf=4.0, usd="0.0015"),
            ev(HT.URL, True, 0, cat=None, ms=8.0, usd="0.002"),
            ev(HT.MISS, False, -6000, cat=VT.DYNAMIC, ms=10.0, up=200.0),
            ev(HT.MISS, False, -1500, cat=VT.SEMI_STATIC, ms=6.0, up=None),
            ev(HT.BYPASS, False, -1800, bypass_reason="compliance:zdr", ms=2.0),
            ev(HT.BYPASS, False, -1800, bypass_reason=None, ms=2.0),
        ]
        assert await store.record_events_batch(events) == 11
        snap = await store.get_metrics_snapshot(
            window_seconds=7200, bucket_seconds=3600, now=BASE_NOW
        )
        assert (snap.window_hours, snap.total_lookups, snap.total_hits) == (2, 9, 5)
        assert (snap.total_misses, snap.total_bypasses, snap.quota_calls_avoided) == (2, 2, 5)
        assert snap.hit_rate == round(5 / 7, 4) and snap.estimated_savings_usd == Decimal("0.012")
        assert snap.hits_by_tier == {"bm25": 1, "exact": 1, "hybrid": 1, "semantic": 1, "url": 1}
        assert snap.bypasses_by_reason == {"compliance:zdr": 1, "policy": 1}
        assert (snap.avg_hit_latency_ms, snap.avg_miss_latency_ms) == (8.0, 200.0)
        assert snap.speedup_factor == 25.0 and snap.avg_passthrough_ms == round(48 / 9, 2)
        assert snap.storage_entries == 4 and snap.storage_bytes > 0
        assert (snap.head_hit_share, snap.one_hit_tail_ratio) == (round(3 / 5, 4), 0.75)
        cats = {c.category: c for c in snap.categories}
        ev_c, semi_c = cats[VT.EVERGREEN], cats[VT.SEMI_STATIC]
        assert (ev_c.entries, ev_c.pinned_entries, ev_c.hits) == (1, 1, 2)
        assert (ev_c.avg_ttl_seconds, semi_c.entries, semi_c.hits, semi_c.misses) == (600, 2, 1, 1)
        assert [b.bucket_start.hour for b in snap.timeline] == [10, 11, 12]
        assert (snap.timeline[0].exact_hits, snap.timeline[0].misses) == (1, 1)
        assert (snap.timeline[1].bm25_hits, snap.timeline[1].bypasses) == (1, 2)
        assert (snap.timeline[2].url_hits, snap.timeline[2].savings_usd) == (1, Decimal("0.002"))
        row = _sql(
            db_path, "SELECT query_preview FROM cache_events WHERE query_preview IS NOT NULL"
        )
        assert len(row[0]) == 160


async def test_bug08_hot_queries_excludes_zero_hits_and_orders_deterministically(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "hot.db"
    t, t_old, t_new = _Tenant(), BASE_NOW - timedelta(seconds=60), BASE_NOW - timedelta(seconds=10)
    async with _open_store(db_path) as store:
        for e in (
            t.entry("exact", "k-zero", "never hit", hit_count=0),
            t.entry("exact", "k-exp", "expired hot", ttl=10, hit_count=99),
            t.entry("exact", "k-top", "top query", pinned=True, cost="0.01", hit_count=5),
            t.entry("exact", "k-tie-b", "tie b", accessed=t_old, hit_count=2),
            t.entry("exact", "k-tie-a", "tie a", accessed=t_old, hit_count=2),
            t.entry("exact", "k-low", "low neg cost", accessed=t_old, hit_count=1),
        ):
            await store.put_exact(e)
        await store.put_document(t.entry("doc", "d-zero", "https://example.com/zero", hit_count=0))
        await store.put_document(
            t.entry("doc", "d-new", "https://example.com/hot", accessed=t_new, hit_count=2)
        )
        q = "UPDATE exact_search_cache SET estimated_unit_cost_usd='-5' WHERE cache_key='k-low'"
        _sql(db_path, q)
        hot = (await store.get_metrics_snapshot(now=BASE_NOW, top_queries=10)).hot_queries
        assert [(h.label, h.kind, h.hit_count) for h in hot] == [
            ("top query", "search", 5),
            ("https://example.com/hot", "fetch", 2),
            ("tie a", "search", 2),
            ("tie b", "search", 2),
            ("low neg cost", "search", 1),
        ]
        assert hot[0].pinned is True and hot[0].estimated_savings_usd == Decimal("0.05")
        assert hot[-1].estimated_savings_usd == Decimal("0")
        top2 = (await store.get_metrics_snapshot(now=BASE_NOW, top_queries=2)).hot_queries
        assert [h.label for h in top2] == ["top query", "https://example.com/hot"]


async def test_tenant_scope_isolation_project_account_global_and_unknown(tmp_path: Path) -> None:
    db_path = tmp_path / "tenants.db"
    t_a1, t_b = _Tenant(), _Tenant()
    t_a2, acct_a = _Tenant(acct=t_a1.acct, two_part=True), f"account:{t_a1.acct}"
    async with _open_store(db_path) as store:
        for e in (
            t_a1.entry("exact", "k-a1", "tenant a1", hit_count=2),
            t_a2.entry("exact", "k-a2", "tenant a2", hit_count=2),
            t_a1.entry("exact", "k-acct", "acct a shared", scope=acct_a, hit_count=2),
            t_b.entry("exact", "k-b", "tenant b", hit_count=2),
        ):
            await store.put_exact(e)
        evs = [t_a1.ev(HT.EXACT, True), t_a2.ev(HT.SEMANTIC, True), t_b.ev(HT.MISS, False, up=50.0)]
        await store.record_events_batch(evs)
        for scope, expected, exp_hot in (
            (t_a1.scope, (1, 0, 1), ["tenant a1"]),
            (t_a2.scope, (1, 0, 1), ["tenant a2"]),
            (acct_a, (2, 0, 1), ["acct a shared"]),
            (f"  {t_b.scope}  ", (0, 1, 1), ["tenant b"]),
            ("custom:unknown", (0, 0, 0), []),
            ("project:a b:c", (0, 0, 0), []),
            (None, (2, 1, 4), ["acct a shared", "tenant a1", "tenant a2", "tenant b"]),
        ):
            snap = await store.get_metrics_snapshot(scope=scope, now=BASE_NOW)
            assert (snap.total_hits, snap.total_misses, snap.storage_entries) == expected
            assert sorted(h.label for h in snap.hot_queries) == exp_hot


@pytest.mark.parametrize(
    ("call", "exc_type", "pattern"),
    [
        (lambda s: s.get_metrics_snapshot(window_seconds=True), TypeError, "integer"),
        (lambda s: s.get_metrics_snapshot(window_seconds=0), ValueError, ">= 1"),
        (lambda s: s.get_metrics_snapshot(bucket_seconds=False), TypeError, "integer"),
        (lambda s: s.get_metrics_snapshot(bucket_seconds=-5), ValueError, ">= 1"),
        (lambda s: s.get_metrics_snapshot(top_queries=True), TypeError, "integer"),
        (lambda s: s.get_metrics_snapshot(top_queries=0), ValueError, ">= 1"),
        (lambda s: s.get_metrics_snapshot(scope=""), ValueError, "non-empty"),
        (lambda s: s.get_metrics_snapshot(scope="   "), ValueError, "non-empty"),
        (lambda s: s.get_metrics_snapshot(scope=123), TypeError, "string or None"),
        (lambda s: s.get_metrics_snapshot(now=datetime(2026, 12, 10, 12, 0)), ValueError, "aware"),
        (lambda s: s.record_events_batch("raw"), TypeError, "not str or bytes"),
        (lambda s: s.record_events_batch(b"raw"), TypeError, "not str or bytes"),
        (lambda s: s.record_events_batch(["not-an-event"]), TypeError, "CacheEventRecord"),
    ],
)
async def test_boundary_validation_rejects_invalid_inputs(
    tmp_path: Path, call: Any, exc_type: type[Exception], pattern: str
) -> None:
    async with _open_store(tmp_path / "bounds.db") as store:
        with pytest.raises(exc_type, match=pattern):
            await call(store)
