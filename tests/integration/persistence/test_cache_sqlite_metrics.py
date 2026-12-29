"""Real-SQLite integration tests for batch event ingestion and SQL GROUP BY cache metrics."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, closing
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

from polyweb.models import cache as cm
from polyweb.persistence.cache import CacheMetricsStore, SQLiteCacheMetrics, SQLiteCacheStore

BASE_NOW = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
PRE_1970 = datetime(1969, 12, 31, 23, 59, 50, tzinfo=UTC)
INF, MAX_I = float("inf"), (1 << 63) - 1
HT, VT = cm.CacheHitTier, cm.CacheVolatilityTier
_K = {"cat": "category", "ms": "lookup_ms", "inf": "model_inference_ms", "up": "upstream_ms"}
_EX = {"operation": "search", "provider": "exa", "context_hash": "ctx-1", "cached_limit": 10}


class _Tenant:
    """Compact factory for tenant-scoped entries and events."""

    def __init__(self, *, acct: UUID | None = None, two_part: bool = False) -> None:
        self.acct, self.proj = acct or uuid4(), uuid4()
        self.scope = f"project:{self.proj}" if two_part else f"project:{self.acct}:{self.proj}"

    def entry(self, kind: str, key: str, label: str | None = None, **kw: Any) -> Any:
        ts = BASE_NOW - timedelta(seconds=60)
        ttl = int(kw.pop("ttl", 300 if kind == "exact" else 600))
        cost_raw = kw.pop("cost", "0.005" if kind == "exact" else "0.002")
        cost = None if cost_raw is None else Decimal(str(cost_raw))
        base: dict[str, Any] = {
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
            doc = {"provider": "firecrawl", "canonical_url": url, "extraction_profile_hash": "ep-1"}
            return cm.DocumentCacheEntry(**base, **doc)
        q = label or f"query {key}"
        return cm.ExactCacheEntry(**base, **_EX, normalized_query=q.lower(), raw_query=q)

    def ev(self, tier: cm.CacheHitTier, hit: bool, dt: int = -30, **kw: Any) -> cm.CacheEventRecord:
        m = {_K.get(k, k): v for k, v in kw.items()}
        op, prov = ("fetch", None) if tier is HT.URL else ("search", "exa")
        usd_raw = m.pop("usd", "0")
        return cm.CacheEventRecord(
            project_id=self.proj,
            account_id=self.acct,
            operation=op,
            provider=prov,
            tier=tier,
            hit=hit,
            estimated_savings_usd=None if usd_raw is None else Decimal(str(usd_raw)),
            observed_at=m.pop("at", BASE_NOW + timedelta(seconds=dt)),
            **m,
        )


_T = _Tenant()


@asynccontextmanager
async def _open_store(db_path: Path) -> AsyncIterator[SQLiteCacheStore]:
    store = SQLiteCacheStore(db_path)
    try:
        yield store
    finally:
        await store.aclose()


def _sql(db_path: Path, stmt: str, params: tuple[Any, ...] = ()) -> Any:
    with closing(sqlite3.connect(db_path)) as conn:
        row = conn.execute(stmt, params).fetchone()
        conn.commit()
        return row


async def test_empty_snapshot_noop_batch_and_lock_free_reads(tmp_path: Path) -> None:
    db_path = tmp_path / "empty.db"
    ist_now = BASE_NOW.astimezone(timezone(timedelta(hours=5, minutes=30)))
    async with _open_store(db_path) as store:
        assert isinstance(store, CacheMetricsStore)
        assert isinstance(store.metrics, SQLiteCacheMetrics)
        with closing(sqlite3.connect(db_path, isolation_level=None)) as ext:
            ext.execute("BEGIN IMMEDIATE")
            try:
                assert await asyncio.wait_for(store.record_events_batch([]), 0.5) == 0
                assert await asyncio.wait_for(store.record_events_batch(e for e in ()), 0.5) == 0
                snap = await asyncio.wait_for(
                    store.get_metrics_snapshot(now=ist_now, bucket_seconds=900), 0.5
                )
                wall = await asyncio.wait_for(store.get_metrics_snapshot(), 0.5)
            finally:
                ext.execute("ROLLBACK")
        assert (snap.window_hours, snap.total_lookups, snap.hit_rate) == (24, 0, 0.0)
        assert snap.hits_by_tier == {} and snap.bypasses_by_reason == {} and snap.hot_queries == []
        assert snap.estimated_savings_usd == Decimal("0") and snap.speedup_factor is None
        assert (snap.storage_entries, snap.storage_bytes) == (0, 0)
        assert snap.generated_at == BASE_NOW and snap.generated_at.tzinfo is UTC
        assert wall.generated_at.tzinfo is UTC and len(snap.timeline) == 1
        assert snap.timeline[0].bucket_start == BASE_NOW and len(snap.categories) == 4
        assert all(c.entries == 0 for c in snap.categories)
        for hour, minute in ((0, 30), (12, 0), (23, 30)):
            ts = datetime(2026, 12, 10, hour, minute, tzinfo=UTC)
            empty_all = await store.get_metrics_snapshot(
                window_seconds=None, bucket_seconds=86_400, now=ts
            )
            assert (empty_all.window_hours, empty_all.total_lookups) == (24, 0)


async def test_batch_events_sql_groupby_snapshot_buckets_and_window_bounds(tmp_path: Path) -> None:
    db_path, t = tmp_path / "metrics.db", _Tenant()
    async with _open_store(db_path) as store:
        for e in (
            t.entry("exact", "k-ev", category=VT.EVERGREEN, pinned=True, ttl=600, hit_count=3),
            t.entry("exact", "k-dyn", category=VT.DYNAMIC, ttl=300, hit_count=1),
            t.entry("exact", "k-exp", ttl=10),
            t.entry("exact", "k-bad", ttl=300, hit_count=1),
        ):
            await store.put_exact(e)
        await store.put_document(t.entry("doc", "d-url", category=VT.SEMI_STATIC, ttl=900))
        q = "UPDATE exact_search_cache SET category='bogus', estimated_unit_cost_usd='bad'"
        _sql(db_path, f"{q} WHERE cache_key='k-bad'")
        ev, long_q = t.ev, "q" * 200
        events = [
            ev(HT.EXACT, True, -7201),
            ev(HT.EXACT, True, 1),
            ev(HT.EXACT, True, -7200, cat=VT.EVERGREEN, ms=4.0, usd="0.005", query_preview=long_q),
            ev(HT.SEMANTIC, True, -6600, cat=VT.EVERGREEN, ms=12.0, inf=8.0, usd="0.0025"),
            ev(HT.BM25, True, -1800, cat=VT.DYNAMIC, ms=6.0, usd="0.001"),
            ev(HT.HYBRID, True, -1740, cat=VT.DYNAMIC, ms=10.0, inf=4.0, usd="0.0015"),
            ev(HT.URL, True, 0, cat=None, ms=8.0, usd="0.002"),
            ev(HT.EXACT, True, -60, cat=VT.SEMI_STATIC, ms=5.0, usd=None),
            ev(HT.MISS, False, -6000, cat=VT.DYNAMIC, ms=10.0, up=200.0),
            ev(HT.MISS, False, -1500, cat=VT.SEMI_STATIC, ms=6.0, up=None),
            ev(HT.BYPASS, False, -1800, bypass_reason="compliance:zdr", ms=2.0),
            ev(HT.BYPASS, False, -1800, bypass_reason=None, ms=2.0),
        ]
        assert await store.record_events_batch(events) == 12
        snap = await store.get_metrics_snapshot(window_seconds=7200, now=BASE_NOW)
        assert (snap.window_hours, snap.total_lookups, snap.total_hits) == (2, 10, 6)
        assert (snap.total_misses, snap.total_bypasses, snap.quota_calls_avoided) == (2, 2, 6)
        assert snap.unpriced_hits == 1 and snap.timeline[1].unpriced_hits == 1
        assert snap.hit_rate == round(6 / 8, 4) and snap.estimated_savings_usd == Decimal("0.012")
        assert sum((b.savings_usd for b in snap.timeline), Decimal("0")) == Decimal("0.012")
        assert snap.hits_by_tier == {"bm25": 1, "exact": 2, "hybrid": 1, "semantic": 1, "url": 1}
        assert snap.bypasses_by_reason == {"compliance:zdr": 1, "policy": 1}
        assert (snap.avg_hit_latency_ms, snap.avg_miss_latency_ms) == (7.5, 200.0)
        assert snap.speedup_factor == round(200.0 / 7.5, 1) and snap.avg_passthrough_ms == 5.3
        assert snap.storage_entries == 4 and snap.storage_bytes > 0
        assert (snap.head_hit_share, snap.one_hit_tail_ratio) == (round(3 / 5, 4), 0.75)
        cats = {c.category: c for c in snap.categories}
        ev_c, semi_c = cats[VT.EVERGREEN], cats[VT.SEMI_STATIC]
        assert (ev_c.entries, ev_c.pinned_entries, ev_c.hits) == (1, 1, 2)
        assert (ev_c.avg_ttl_seconds, semi_c.entries, semi_c.hits, semi_c.misses) == (600, 2, 2, 1)
        assert [b.bucket_start.hour for b in snap.timeline] == [10, 11, 12]
        assert (snap.timeline[0].exact_hits, snap.timeline[0].misses) == (1, 1)
        assert (snap.timeline[1].bm25_hits, snap.timeline[1].bypasses) == (1, 2)
        assert (snap.timeline[2].url_hits, snap.timeline[2].savings_usd) == (1, Decimal("0.002"))
        qp = _sql(db_path, "SELECT query_preview FROM cache_events WHERE query_preview IS NOT NULL")
        assert len(qp[0]) == 160
        # 90d and all-time windows include older events while still excluding future rows.
        await store.record_events_batch(
            [
                ev(HT.EXACT, True, -(60 * 86_400), usd="0.01"),
                ev(HT.EXACT, True, -(120 * 86_400), usd="0.02"),
            ]
        )
        s90 = await store.get_metrics_snapshot(
            window_seconds=90 * 86_400, bucket_seconds=86_400, now=BASE_NOW
        )
        assert (s90.window_hours, s90.total_hits) == (2160, 8)
        s_all = await store.get_metrics_snapshot(
            window_seconds=None, bucket_seconds=86_400, now=BASE_NOW
        )
        assert s_all.total_hits == 9 and s_all.window_hours >= 120 * 24


async def test_unpriced_upstream_hit_increments_unpriced_hits_not_upstream_savings(
    tmp_path: Path,
) -> None:
    db_path, t = tmp_path / "upstream-unpriced.db", _Tenant()
    async with _open_store(db_path) as store:
        ev = cm.CacheEventRecord(
            project_id=t.proj,
            account_id=t.acct,
            operation="fetch",
            provider="scrapecreators",
            tier=HT.UPSTREAM,
            hit=True,
            origin=cm.CacheOrigin.UPSTREAM,
            estimated_savings_usd=None,
            observed_at=BASE_NOW - timedelta(seconds=30),
        )
        assert await store.record_events_batch([ev]) == 1
        snap = await store.get_metrics_snapshot(window_seconds=3600, now=BASE_NOW)
        assert snap.upstream_hits == 1 and snap.unpriced_hits == 1
        assert snap.upstream_savings_usd == Decimal("0")
        assert snap.estimated_savings_usd == Decimal("0")
        assert snap.timeline[-1].unpriced_hits == 1
        assert snap.timeline[-1].upstream_savings_usd == Decimal("0")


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
            t.entry("exact", "k-unp", "unpriced query", accessed=t_old, cost=None, hit_count=1),
        ):
            await store.put_exact(e)
        await store.put_document(t.entry("doc", "d-zero", "https://example.com/zero", hit_count=0))
        d_new = t.entry("doc", "d-new", "https://example.com/hot", accessed=t_new, hit_count=2)
        await store.put_document(d_new)
        q = "UPDATE exact_search_cache SET estimated_unit_cost_usd='-5' WHERE cache_key='k-low'"
        _sql(db_path, q)
        hot = (await store.get_metrics_snapshot(now=BASE_NOW, top_queries=10)).hot_queries
        exp = [
            ("top query", "search", 5),
            ("https://example.com/hot", "fetch", 2),
            ("tie a", "search", 2),
            ("tie b", "search", 2),
            ("low neg cost", "search", 1),
            ("unpriced query", "search", 1),
        ]
        assert [(h.label, h.kind, h.hit_count) for h in hot] == exp
        assert hot[0].pinned is True and hot[0].estimated_savings_usd == Decimal("0.05")
        assert hot[-2].estimated_savings_usd == Decimal("0")
        assert hot[-1].estimated_savings_usd is None
        top2 = (await store.get_metrics_snapshot(now=BASE_NOW, top_queries=2)).hot_queries
        assert [h.label for h in top2] == ["top query", "https://example.com/hot"]


async def test_tenant_scope_isolation_project_account_global_and_unknown(tmp_path: Path) -> None:
    db_path, t_a1, t_b, t_c = tmp_path / "tenants.db", _Tenant(), _Tenant(), _Tenant()
    t_a2, acct_a = _Tenant(acct=t_a1.acct, two_part=True), f"account:{t_a1.acct}"
    a2_full = f"project:{t_a1.acct}:{t_a2.proj}"
    async with _open_store(db_path) as store:
        for e in (
            t_a1.entry("exact", "k-a1", "a1", hit_count=2),
            t_a2.entry("exact", "k-a2", "a2", scope=a2_full, hit_count=2),
            t_a1.entry("exact", "k-acct", "acct-a", scope=acct_a, hit_count=2),
            t_b.entry("exact", "k-b", "b", hit_count=2),
            t_c.entry("exact", "k-bad", "bad-sc", scope="custom:unknown", hit_count=2),
            t_c.entry("exact", "k-ws", "ws-sc", scope="project:a b:c", hit_count=2),
        ):
            await store.put_exact(e)
        evs = [t_a1.ev(HT.EXACT, True), t_a2.ev(HT.SEMANTIC, True), t_b.ev(HT.MISS, False, up=50.0)]
        await store.record_events_batch(evs)
        bad = (
            f"project:{t_b.acct}:{t_a1.proj}",
            "custom:unknown",
            "project:a b:c",
            "project:a:b:c",
        )
        cases = [
            (t_a1.scope, (1, 0, 1), ["a1"]),
            (t_a2.scope, (1, 0, 1), ["a2"]),
            (acct_a, (2, 0, 1), ["acct-a"]),
            (f"  {t_b.scope}  ", (0, 1, 1), ["b"]),
            (None, (2, 1, 6), ["a1", "a2", "acct-a", "b", "bad-sc", "ws-sc"]),
            *((s, (0, 0, 0), []) for s in (*bad, "account:a:b")),
        ]
        for scope, expected, exp_hot in cases:
            snap = await store.get_metrics_snapshot(scope=scope, now=BASE_NOW)
            assert (snap.total_hits, snap.total_misses, snap.storage_entries) == expected
            assert sum(c.entries for c in snap.categories) == snap.storage_entries
            assert sorted(h.label for h in snap.hot_queries) == exp_hot


async def test_pre1970_floor_buckets_and_corrupt_rows_resilience(tmp_path: Path) -> None:
    db_path, t = tmp_path / "corrupt.db", _Tenant()
    p, a, ts = str(t.proj), str(t.acct), int(BASE_NOW.timestamp()) - 10
    t70 = datetime(1970, 1, 1, 0, 0, 10, tzinfo=UTC)
    async with _open_store(db_path) as store:
        evs = (t.ev(HT.EXACT, True, at=PRE_1970), t.ev(HT.EXACT, True, at=t70))
        assert await store.record_events_batch(e for e in evs) == 2
        s70 = await store.get_metrics_snapshot(now=t70 + timedelta(seconds=50), window_seconds=3600)
        assert [(b.bucket_start.year, b.bucket_start.hour) for b in s70.timeline] == [
            (1969, 23),
            (1970, 0),
        ]
        s69 = await store.get_metrics_snapshot(
            now=PRE_1970 - timedelta(minutes=9), window_seconds=60
        )
        assert s69.timeline[0].bucket_start == datetime(1969, 12, 31, 23, 0, tzinfo=UTC)
        await store.put_exact(t.entry("exact", "k-ok", category=VT.EVERGREEN, hit_count=3))
        await store.put_exact(t.entry("exact", "k-neg", category=VT.REALTIME, hit_count=1))
        q = "UPDATE exact_search_cache SET payload_bytes=-50, hit_count=-3 WHERE cache_key='k-neg'"
        _sql(db_path, q)
        ev1 = t.ev(HT.EXACT, True, cat=VT.EVERGREEN, ms=4.0, usd="0.003")
        await store.record_events_batch([ev1, t.ev(HT.MISS, False, ms=6.0, up=200.0)])
        cols = (
            "project_id,account_id,operation,tier,hit,category,lookup_ms,"
            "model_inference_ms,upstream_ms,estimated_savings_usd,observed_at"
        )
        ins = f"INSERT INTO cache_events ({cols}) VALUES ({','.join('?' * 11)})"
        for row in (
            (p, a, "search", "exact", 1, "dynamic", 9e999, 9e999, None, "1e309", ts),
            (p, a, "search", "miss", 0, "dynamic", 9e999, 0.0, 9e999, "0", ts),
            (p, a, "search", "miss", 1, "evergreen", 999.0, 0.0, None, "99.0", ts),
        ):
            _sql(db_path, ins, row)
        snap = await store.get_metrics_snapshot(now=BASE_NOW)
        cats = {c.category: c for c in snap.categories}
        lats = (snap.avg_hit_latency_ms, snap.avg_miss_latency_ms, snap.avg_passthrough_ms)
        assert lats == (4.0, 200.0, 5.0) and snap.estimated_savings_usd == Decimal("0.003")
        assert cats[VT.EVERGREEN].hits == 1 and cats[VT.REALTIME].payload_bytes == 0
        assert snap.head_hit_share == 1.0


_INT_K = ("window_seconds", "bucket_seconds", "top_queries")
_BAD_BOUNDS = [*({k: v} for k in _INT_K for v in (0, 2**63)), {"bucket_seconds": -5}]
_INF_USD = _T.ev(HT.EXACT, True).model_copy(update={"estimated_savings_usd": Decimal("Infinity")})
_BAD_INF = [
    *([_T.ev(HT.EXACT, True, **{k: INF})] for k in ("ms", "inf")),
    [_T.ev(HT.MISS, False, up=INF)],
    [_INF_USD],
]


@pytest.mark.parametrize(
    ("kind", "args", "exc_type", "pattern"),
    [
        ("snap", [{k: True} for k in _INT_K], TypeError, "integer"),
        ("snap", _BAD_BOUNDS, ValueError, "between 1"),
        ("snap", [{"window_seconds": MAX_I, "now": PRE_1970}], ValueError, "64-bit"),
        ("snap", [{"scope": ""}, {"scope": "   "}], ValueError, "non-empty"),
        ("snap", [{"scope": 123}], TypeError, "string or None"),
        ("snap", [{"now": "2026-12-10T12:00:00Z"}, {"now": 12345}], TypeError, "datetime"),
        ("snap", [{"now": datetime(2026, 12, 10, 12, 0)}], ValueError, "aware"),
        ("batch", [None, 0, False, 0.0, {}, memoryview(b""), "raw", b"raw"], TypeError, "iterable"),
        ("batch", [["not-an-event"]], TypeError, "CacheEventRecord"),
        ("batch", _BAD_INF, ValueError, "finite"),
        ("batch", [[_T.ev(HT.MISS, True)], [_T.ev(HT.EXACT, False)]], ValueError, "contradicts"),
    ],
)
async def test_boundary_validation_rejects_invalid_inputs(
    tmp_path: Path, kind: str, args: list[Any], exc_type: type[Exception], pattern: str
) -> None:
    async with _open_store(tmp_path / "bounds.db") as store:
        for arg in args:
            fn = store.get_metrics_snapshot if kind == "snap" else store.record_events_batch
            with pytest.raises(exc_type, match=pattern):
                await (fn(**arg) if kind == "snap" else fn(arg))
