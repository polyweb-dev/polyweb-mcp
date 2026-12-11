"""Unit tests for CacheService L1 exact, L3 URL, singleflight, fail-open, and purge."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from polyweb.models.cache import (
    CacheEventRecord,
    CacheHitTier,
    CachePolicyDecision,
    CacheRetrievalMode,
    CacheScope,
    CacheVolatilityTier,
    DocumentCacheEntry,
    EffectiveCachePolicy,
    ExactCacheEntry,
)
from polyweb.models.contracts import (
    CostSource,
    FetchedDocument,
    FetchRequest,
    FetchResponse,
    SearchRequest,
    SearchResponse,
    SearchResult,
    UnitKind,
    UsageCost,
    UsageEvent,
    UsageOperation,
)
from polyweb.models.observability import ActorType, ExecutionAttribution, TraceSpanName
from polyweb.models.provider_options import BraveSearchOptions, SearchProviderOptions
from polyweb.persistence.cache.factory import open_sqlite_cache_bundle
from polyweb.persistence.storage import SQLiteRepository, UsageBatchEntry
from polyweb.services.cache_service import (
    CacheService,
    SemanticEngineHook,
    SemanticLookupOutcome,
    _l2_flight_key,
)


def _search_response(query: str, count: int = 5) -> SearchResponse:
    return SearchResponse(
        query=query,
        provider="exa",
        results=[
            SearchResult(
                title=f"Result {i}",
                url=f"https://example.com/r/{i}",
                snippet=f"Clean snippet {i}",
            )
            for i in range(count)
        ],
        usage=UsageEvent(
            provider="exa",
            operation=UsageOperation.SEARCH,
            units=Decimal("0.005"),
            unit_kind=UnitKind.USD,
            display_unit="USD",
            observed_at=datetime.now(UTC),
        ),
    )


async def test_cache_service_l1_exact_hit_superset_slice_and_item_provenance(
    tmp_path: Path,
) -> None:
    now = [datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)]
    bundle = open_sqlite_cache_bundle(tmp_path / "cache.db")
    svc = CacheService(bundle, clock=lambda: now[0])
    acct, proj = uuid4(), uuid4()
    attr = ExecutionAttribution(project_id=proj, actor_type=ActorType.HUMAN, actor_id=uuid4())
    policy = EffectiveCachePolicy(cache_enabled=True, cache_ttl_seconds=600)
    calls = 0

    async def upstream() -> SearchResponse:
        nonlocal calls
        calls += 1
        return _search_response("what is hnsw", count=5)

    try:
        # 1st call: miss + write-through
        r1 = await svc.execute_search(
            SearchRequest(query="What is HNSW?", limit=5),
            policy=policy,
            account_id=acct,
            attribution=attr,
            provider_key="exa",
            upstream=upstream,
        )
        assert calls == 1
        assert r1.cache is not None
        assert r1.cache.cached is False
        assert r1.cache.tier is CacheHitTier.MISS
        assert all(item.cache is not None and item.cache.cached is False for item in r1.results)

        # Advance clock 42s; 2nd call with normalized equivalent query & smaller limit -> L1 HIT
        now[0] = now[0] + timedelta(seconds=42)
        r2 = await svc.execute_search(
            SearchRequest(query="  what   is hnsw ", limit=2),
            policy=policy,
            account_id=acct,
            attribution=attr,
            provider_key="exa",
            upstream=upstream,
        )
        assert calls == 1
        assert len(r2.results) == 2
        assert r2.cache is not None
        assert r2.cache.cached is True
        assert r2.cache.tier is CacheHitTier.EXACT
        assert r2.cache.age_seconds == 42
        assert r2.cache.estimated_savings_usd == Decimal("0.005")
        assert r2.usage is not None
        assert r2.usage.units == Decimal("0")
        assert r2.usage.unit_kind is UnitKind.FREE
        assert all(
            item.cache is not None and item.cache.cached is True and item.cache.age_seconds == 42
            for item in r2.results
        )
    finally:
        await svc.aclose()


async def test_cache_service_l3_fetch_canonical_url_and_project_private_write(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    bundle = open_sqlite_cache_bundle(tmp_path / "cache.db")
    svc = CacheService(bundle, clock=lambda: now)
    acct, proj_a, proj_b = uuid4(), uuid4(), uuid4()
    attr_a = ExecutionAttribution(project_id=proj_a, actor_type=ActorType.HUMAN, actor_id=uuid4())
    attr_b = ExecutionAttribution(project_id=proj_b, actor_type=ActorType.HUMAN, actor_id=uuid4())
    calls = 0

    async def upstream() -> FetchResponse:
        nonlocal calls
        calls += 1
        return FetchResponse(
            provider="exa",
            document=FetchedDocument(
                url="https://example.com/guide",
                content="Hello Polyweb caching documentation " * 20,
                title="Guide",
                fetched_at=now,
                metadata={"etag": '"abc"'},
            ),
        )

    try:
        # Project A writes under account scope -> Project B reads under project_private_write
        await svc.execute_fetch(
            FetchRequest(url="https://www.example.com/guide/?utm_source=x#top"),
            policy=EffectiveCachePolicy(cache_scope=CacheScope.ACCOUNT),
            account_id=acct,
            attribution=attr_a,
            provider_key="exa",
            upstream=upstream,
        )
        assert calls == 1

        # Project B with project_private_write hits shared account entry + slices max_chars
        r_b = await svc.execute_fetch(
            FetchRequest(url="http://example.com/guide", max_chars=40),
            policy=EffectiveCachePolicy(cache_scope=CacheScope.PROJECT_PRIVATE_WRITE),
            account_id=acct,
            attribution=attr_b,
            provider_key="exa",
            upstream=upstream,
        )
        assert calls == 1
        assert r_b.cache is not None and r_b.cache.cached is True
        assert r_b.cache.tier is CacheHitTier.URL
        assert len(r_b.document.content) == 40
    finally:
        await svc.aclose()


async def test_cache_service_singleflight_coalesces_stampede(tmp_path: Path) -> None:
    bundle = open_sqlite_cache_bundle(tmp_path / "cache.db")
    svc = CacheService(bundle)
    acct, proj = uuid4(), uuid4()
    attr = ExecutionAttribution(project_id=proj, actor_type=ActorType.HUMAN, actor_id=uuid4())
    policy = EffectiveCachePolicy(cache_enabled=True)
    calls = 0

    async def slow_upstream() -> SearchResponse:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return _search_response("stampede query")

    try:
        responses = await asyncio.gather(
            *(
                svc.execute_search(
                    SearchRequest(query="stampede query"),
                    policy=policy,
                    account_id=acct,
                    attribution=attr,
                    provider_key="exa",
                    upstream=slow_upstream,
                )
                for _ in range(8)
            )
        )
        assert calls == 1
        cached_flags = [bool(r.cache and r.cache.cached) for r in responses]
        assert cached_flags.count(False) == 1
        assert cached_flags.count(True) == 7
    finally:
        await svc.aclose()


async def test_cache_service_fails_open_when_store_errors(tmp_path: Path) -> None:
    bundle = open_sqlite_cache_bundle(tmp_path / "cache.db")

    async def broken_get(**_kwargs):
        raise RuntimeError("disk offline")

    bundle.store.get_exact = broken_get  # type: ignore[method-assign]
    svc = CacheService(bundle)
    acct, proj = uuid4(), uuid4()
    attr = ExecutionAttribution(project_id=proj, actor_type=ActorType.HUMAN, actor_id=uuid4())
    calls = 0

    async def upstream() -> SearchResponse:
        nonlocal calls
        calls += 1
        return _search_response("resilience test")

    try:
        resp = await svc.execute_search(
            SearchRequest(query="resilience test"),
            policy=EffectiveCachePolicy(cache_enabled=True),
            account_id=acct,
            attribution=attr,
            provider_key="exa",
            upstream=upstream,
        )
        assert calls == 1
        assert resp.results
    finally:
        await svc.aclose()


async def test_document_satisfies_request_checks_max_chars_max_age_and_etag(
    tmp_path: Path,
) -> None:
    from polyweb.models.provider_options import FetchProviderOptions, TinyfishFetchOptions
    from polyweb.services.cache_service import _document_satisfies_request

    del tmp_path
    now = datetime(2026, 12, 10, 12, 5, 0, tzinfo=UTC)
    created = now - timedelta(seconds=120)
    entry = DocumentCacheEntry(
        cache_key="doc-1",
        scope="proj:1",
        project_id=uuid4(),
        account_id=uuid4(),
        canonical_url="https://example.com/doc",
        extraction_profile_hash="h",
        provider="exa",
        max_chars=500,
        payload_json="{}",
        payload_bytes=2,
        etag='"v1"',
        created_at=created,
        expires_at=now + timedelta(seconds=600),
        last_accessed_at=created,
    )
    decision = CachePolicyDecision(allow_read=True, allow_write=True)
    # Needs more chars than cached -> miss
    assert (
        _document_satisfies_request(
            entry, FetchRequest(url="https://example.com/doc", max_chars=1000), decision, now
        )
        is False
    )
    # Caller max_age exceeded -> miss
    stale_decision = CachePolicyDecision(
        allow_read=True, allow_write=True, caller_max_age_seconds=60
    )
    assert (
        _document_satisfies_request(
            entry, FetchRequest(url="https://example.com/doc", max_chars=200), stale_decision, now
        )
        is False
    )
    # ETag mismatch -> miss; ETag match -> hit
    mismatch_req = FetchRequest(
        url="https://example.com/doc",
        max_chars=200,
        provider_options=FetchProviderOptions(tinyfish=TinyfishFetchOptions(if_none_match='"v2"')),
    )
    match_req = FetchRequest(
        url="https://example.com/doc",
        max_chars=200,
        provider_options=FetchProviderOptions(tinyfish=TinyfishFetchOptions(if_none_match='"v1"')),
    )
    assert _document_satisfies_request(entry, mismatch_req, decision, now) is False
    assert _document_satisfies_request(entry, match_req, decision, now) is True


async def test_cache_service_bypass_never_joins_singleflight_and_uncacheable_not_cached(
    tmp_path: Path,
) -> None:
    from polyweb.models.provider_options import (
        BraveSearchOptions,
        FetchProviderOptions,
        KeenableFetchOptions,
        SearchProviderOptions,
    )

    bundle = open_sqlite_cache_bundle(tmp_path / "cache-sf.db")
    svc = CacheService(bundle)
    acct, proj = uuid4(), uuid4()
    attr = ExecutionAttribution(project_id=proj, actor_type=ActorType.HUMAN, actor_id=uuid4())
    policy = EffectiveCachePolicy(cache_enabled=True)
    try:
        # 1) brave.no_cache=True concurrent with normal caller never joins singleflight
        leader_started = asyncio.Event()
        release_leader = asyncio.Event()
        calls = 0

        async def leader_upstream() -> SearchResponse:
            nonlocal calls
            calls += 1
            leader_started.set()
            await release_leader.wait()
            return _search_response("fresh query")

        async def bypass_upstream() -> SearchResponse:
            nonlocal calls
            calls += 1
            return _search_response("fresh query")

        t_leader = asyncio.create_task(
            svc.execute_search(
                SearchRequest(query="fresh query"),
                policy=policy,
                account_id=acct,
                attribution=attr,
                provider_key="brave",
                upstream=leader_upstream,
            )
        )
        await leader_started.wait()
        bypass_resp = await svc.execute_search(
            SearchRequest(
                query="fresh query",
                provider_options=SearchProviderOptions(brave=BraveSearchOptions(no_cache=True)),
            ),
            policy=policy,
            account_id=acct,
            attribution=attr,
            provider_key="brave",
            upstream=bypass_upstream,
        )
        release_leader.set()
        await t_leader
        assert calls == 2
        assert bypass_resp.cache is not None and bypass_resp.cache.cached is False
        assert bypass_resp.cache.tier is CacheHitTier.BYPASS

        # 2) keenable.live=True on fetch never joins singleflight
        fetch_calls = 0
        f_started = asyncio.Event()
        f_release = asyncio.Event()

        async def f_leader() -> FetchResponse:
            nonlocal fetch_calls
            fetch_calls += 1
            f_started.set()
            await f_release.wait()
            return FetchResponse(
                provider="keenable",
                document=FetchedDocument(
                    url="https://example.com/live",
                    content="normal document body",
                    title="Live",
                    fetched_at=datetime.now(UTC),
                ),
            )

        async def f_bypass() -> FetchResponse:
            nonlocal fetch_calls
            fetch_calls += 1
            return FetchResponse(
                provider="keenable",
                document=FetchedDocument(
                    url="https://example.com/live",
                    content="fresh live body",
                    title="Live",
                    fetched_at=datetime.now(UTC),
                ),
            )

        tf = asyncio.create_task(
            svc.execute_fetch(
                FetchRequest(url="https://example.com/live"),
                policy=policy,
                account_id=acct,
                attribution=attr,
                provider_key="keenable",
                upstream=f_leader,
            )
        )
        await f_started.wait()
        live_resp = await svc.execute_fetch(
            FetchRequest(
                url="https://example.com/live",
                provider_options=FetchProviderOptions(keenable=KeenableFetchOptions(live=True)),
            ),
            policy=policy,
            account_id=acct,
            attribution=attr,
            provider_key="keenable",
            upstream=f_bypass,
        )
        f_release.set()
        await tf
        assert fetch_calls == 2
        assert live_resp.cache is not None and live_resp.cache.cached is False

        # 3) Uncacheable secret-leaking response is NEVER stamped cached=True for followers
        sec_started = asyncio.Event()
        sec_release = asyncio.Event()

        async def leaky_upstream() -> SearchResponse:
            sec_started.set()
            await sec_release.wait()
            return SearchResponse(
                query="leaky query",
                provider="exa",
                results=[
                    SearchResult(
                        title="Leaked",
                        url="https://example.com/leak",
                        snippet="token sk-proj-1234567890abcdefghijklmnop",
                    )
                ],
                usage=UsageEvent(
                    provider="exa",
                    operation=UsageOperation.SEARCH,
                    units=Decimal("0.005"),
                    unit_kind=UnitKind.USD,
                    display_unit="USD",
                    observed_at=datetime.now(UTC),
                ),
            )

        t1 = asyncio.create_task(
            svc.execute_search(
                SearchRequest(query="leaky query"),
                policy=policy,
                account_id=acct,
                attribution=attr,
                provider_key="exa",
                upstream=leaky_upstream,
            )
        )
        await sec_started.wait()
        t2 = asyncio.create_task(
            svc.execute_search(
                SearchRequest(query="leaky query"),
                policy=policy,
                account_id=acct,
                attribution=attr,
                provider_key="exa",
                upstream=leaky_upstream,
            )
        )
        await asyncio.sleep(0)
        sec_release.set()
        r1, r2 = await asyncio.gather(t1, t2)
        assert r1.cache is not None and r1.cache.cached is False
        assert r2.cache is not None and r2.cache.cached is False
        assert r2.cache.estimated_savings_usd is None
    finally:
        await svc.aclose()


async def test_cache_service_leader_cancel_writes_l1_cross_project_isolated_and_disabled_no_events(
    tmp_path: Path,
) -> None:
    import pytest

    bundle = open_sqlite_cache_bundle(tmp_path / "cache-iso.db")
    svc = CacheService(bundle)
    acct, proj_a, proj_b = uuid4(), uuid4(), uuid4()
    attr_a = ExecutionAttribution(project_id=proj_a, actor_type=ActorType.HUMAN, actor_id=uuid4())
    attr_b = ExecutionAttribution(project_id=proj_b, actor_type=ActorType.HUMAN, actor_id=uuid4())
    policy = EffectiveCachePolicy(cache_enabled=True, cache_scope=CacheScope.ACCOUNT)
    try:
        # 1) Leader cancels while follower waits -> L1 write-through still completes!
        started = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def slow_ok() -> SearchResponse:
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()
            return _search_response("leader cancel query")

        t_leader = asyncio.create_task(
            svc.execute_search(
                SearchRequest(query="leader cancel query"),
                policy=policy,
                account_id=acct,
                attribution=attr_a,
                provider_key="exa",
                upstream=slow_ok,
            )
        )
        await started.wait()
        t_follower = asyncio.create_task(
            svc.execute_search(
                SearchRequest(query="leader cancel query"),
                policy=policy,
                account_id=acct,
                attribution=attr_a,
                provider_key="exa",
                upstream=slow_ok,
            )
        )
        await asyncio.sleep(0)
        t_leader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t_leader
        release.set()
        f_resp = await t_follower
        assert f_resp.cache is not None and f_resp.cache.cached is True
        # Subsequent lookup hits L1 written inside the flight (no second upstream call)
        r_after = await svc.execute_search(
            SearchRequest(query="leader cancel query"),
            policy=policy,
            account_id=acct,
            attribution=attr_a,
            provider_key="exa",
            upstream=slow_ok,
        )
        assert calls == 1
        assert r_after.cache is not None and r_after.cache.cached is True

        # 2) Cross-project isolation under CacheScope.ACCOUNT: Project A error never fails B
        a_started = asyncio.Event()
        a_release = asyncio.Event()

        async def proj_a_fail() -> SearchResponse:
            a_started.set()
            await a_release.wait()
            raise RuntimeError("project A private quota failure")

        async def proj_b_ok() -> SearchResponse:
            return _search_response("shared account query")

        ta = asyncio.create_task(
            svc.execute_search(
                SearchRequest(query="shared account query"),
                policy=policy,
                account_id=acct,
                attribution=attr_a,
                provider_key="exa",
                upstream=proj_a_fail,
            )
        )
        await a_started.wait()
        rb = await svc.execute_search(
            SearchRequest(query="shared account query"),
            policy=policy,
            account_id=acct,
            attribution=attr_b,
            provider_key="exa",
            upstream=proj_b_ok,
        )
        a_release.set()
        with pytest.raises(RuntimeError, match="project A private quota failure"):
            await ta
        assert rb.results

        # 3) cache_enabled=False writes zero cache_events rows
        disabled_proj = uuid4()
        attr_off = ExecutionAttribution(
            project_id=disabled_proj, actor_type=ActorType.HUMAN, actor_id=uuid4()
        )
        await svc.execute_search(
            SearchRequest(query="disabled query"),
            policy=EffectiveCachePolicy(cache_enabled=False),
            account_id=acct,
            attribution=attr_off,
            provider_key="exa",
            upstream=proj_b_ok,
        )
        await asyncio.gather(*list(svc._background_tasks), return_exceptions=True)
        await svc.flush_touches()
        metrics = await bundle.store.get_metrics(
            project_id=disabled_proj,
            account_id=acct,
            window_hours=24,
            max_cache_bytes=10_000_000,
            max_entries=100,
            active_backend=policy.backend,
            active_retrieval_mode=policy.retrieval_mode,
            embedding_fingerprint=None,
            now=datetime.now(UTC),
        )
        assert metrics.total_lookups == 0
    finally:
        await svc.aclose()


async def test_verified_plan_fails_closed_when_rank1_raises_execution_error() -> None:
    from types import SimpleNamespace

    from polyweb.models.execution_failures import ExecutionError
    from polyweb.services.execution_cache import _verified_plan

    rank1_id, rank2_id = uuid4(), uuid4()
    resolved_ids: list[object] = []

    class _FakeConfig:
        def allows(self, _op: object) -> bool:
            return True

    cand1 = SimpleNamespace(
        provider="brave",
        binding=SimpleNamespace(id=rank1_id),
        config=_FakeConfig(),
        credential_generation=1,
        prefetched_leg=None,
    )
    cand2 = SimpleNamespace(
        provider="tavily",
        binding=SimpleNamespace(id=rank2_id),
        config=_FakeConfig(),
        credential_generation=1,
        prefetched_leg=None,
    )
    ctx = SimpleNamespace(project_id=uuid4(), account_id=uuid4())

    class _FakeExecution:
        def _can_fast_read_plan(self) -> bool:
            return True

        async def _ranked_candidates_fast(
            self, _ctx: object, _req: object, _op: object, *, prefetch_all: bool = False
        ) -> tuple[object, object, None, list[object]]:
            del prefetch_all
            return object(), ctx, None, [cand1, cand2]

        async def _resolve_leg(
            self, _live: object, binding: object, *_args: object, **_kwargs: object
        ) -> object:
            resolved_ids.append(getattr(binding, "id", None))
            if getattr(binding, "id", None) == rank1_id:
                raise ExecutionError("unreadable pool constraints")
            return SimpleNamespace(lease=SimpleNamespace(release=lambda: None))

        def _leg_allows(self, _leg: object, _req: object, _op: object) -> bool:
            return True

    key, _plan = await _verified_plan(
        _FakeExecution(),
        SearchRequest(query="fail closed test"),
        UsageOperation.SEARCH,
        ctx,  # type: ignore[arg-type]
    )
    assert key is None
    assert resolved_ids == [rank1_id], (
        "Must fail closed on rank-1 ExecutionError, not skip to rank-2"
    )


async def test_record_usage_batch_fast_fallback_savepoint_and_burst_task_bound(
    tmp_path: Path,
) -> None:
    from sqlalchemy import text

    from tests.fixtures.execution import seed_execution_project

    repo = await SQLiteRepository.open(tmp_path / "usage_batch.db")
    bundle = open_sqlite_cache_bundle(tmp_path / "cache_batch.db")
    svc = CacheService(bundle, repository=repo)
    try:
        attr = await seed_execution_project(repo)
        now = datetime.now(UTC)
        good_event = UsageEvent(
            provider="exa",
            operation=UsageOperation.SEARCH,
            units=Decimal("0"),
            unit_kind=UnitKind.FREE,
            display_unit="free",
            observed_at=now,
        )
        bad_attr = ExecutionAttribution(
            project_id=uuid4(), actor_type=ActorType.HUMAN, actor_id=uuid4()
        )
        # 1) Fast path: 2 valid rows with trace_id + 1 bad-FK row -> savepoint isolates bad row
        assert repo.fast is not None
        failed_fast = await repo.record_usage_batch(
            [
                UsageBatchEntry(
                    event=good_event,
                    attribution=attr,
                    trace_id="a" * 32,
                    cost=UsageCost(usd=Decimal("0"), source=CostSource.ESTIMATED),
                ),
                UsageBatchEntry(
                    event=good_event,
                    attribution=bad_attr,
                    trace_id="f" * 32,
                    cost=UsageCost(usd=Decimal("0"), source=CostSource.ESTIMATED),
                ),
                UsageBatchEntry(
                    event=good_event,
                    attribution=attr,
                    trace_id="b" * 32,
                    cost=UsageCost(usd=Decimal("0"), source=CostSource.ESTIMATED),
                ),
            ]
        )
        assert failed_fast == 1

        # 2) SQLAlchemy session fallback when fast is None: preserves trace_id and isolates bad FK
        orig_fast = repo._fast
        repo._fast = None
        try:
            failed_sa = await repo.record_usage_batch(
                [
                    UsageBatchEntry(
                        event=good_event,
                        attribution=attr,
                        trace_id="c" * 32,
                        cost=UsageCost(usd=Decimal("0"), source=CostSource.ESTIMATED),
                    ),
                    UsageBatchEntry(
                        event=good_event,
                        attribution=bad_attr,
                        trace_id="e" * 32,
                        cost=UsageCost(usd=Decimal("0"), source=CostSource.ESTIMATED),
                    ),
                ]
            )
            assert failed_sa == 1
        finally:
            repo._fast = orig_fast

        async with repo.session() as session:
            trace_ids = {
                row[0]
                for row in (
                    await session.execute(
                        text("SELECT trace_id FROM usage_events WHERE project_id = :pid"),
                        {"pid": str(attr.project_id)},
                    )
                ).fetchall()
            }
        assert {"a" * 32, "b" * 32, "c" * 32} <= trace_ids

        # 3) >= 64 hit burst uses single flush loop without spawning per-event burst tasks
        acct = uuid4()
        policy = EffectiveCachePolicy(cache_enabled=True, cache_ttl_seconds=600)
        req = SearchRequest(query="burst hit telemetry test", limit=3)

        async def _upstream() -> SearchResponse:
            return _search_response("burst hit telemetry test", count=3)

        await svc.execute_search(
            req,
            policy=policy,
            account_id=acct,
            attribution=attr,
            provider_key="exa",
            upstream=_upstream,
        )
        for _ in range(80):
            hit = await svc.execute_search(
                req,
                policy=policy,
                account_id=acct,
                attribution=attr,
                provider_key="exa",
                upstream=_upstream,
            )
            assert hit.cache is not None and hit.cache.cached is True
        # No burst storm of per-event tasks in _background_tasks
        assert len(svc._background_tasks) == 0
        await svc.flush_touches()
        metrics = await bundle.store.get_metrics(
            project_id=attr.project_id,
            account_id=acct,
            window_hours=24,
            max_cache_bytes=policy.max_cache_bytes,
            max_entries=policy.max_entries,
            active_backend=policy.backend,
            active_retrieval_mode=policy.retrieval_mode,
            embedding_fingerprint=None,
            now=datetime.now(UTC),
        )
        assert metrics.total_hits == 80
        assert metrics.total_misses == 1
        async with repo.session() as session:
            free_count = (
                await session.execute(
                    text(
                        "SELECT COUNT(*) FROM usage_events "
                        "WHERE project_id = :pid AND unit_kind = 'FREE'"
                    ),
                    {"pid": str(attr.project_id)},
                )
            ).scalar_one()
        # 3 explicit batch rows + 80 cache hit usage rows
        assert free_count == 83
    finally:
        await svc.aclose()
        await repo.close()


async def test_telemetry_flush_touches_waits_for_in_flight_commit_no_stale_read(
    tmp_path: Path,
) -> None:
    bundle = open_sqlite_cache_bundle(tmp_path / "stale_read.db")
    svc = CacheService(bundle)
    acct, proj = uuid4(), uuid4()
    now = datetime.now(UTC)
    write_entered = asyncio.Event()
    release_write = asyncio.Event()
    orig_batch = bundle.store.record_events_batch

    async def _slow_batch(events: object) -> None:
        write_entered.set()
        await release_write.wait()
        await orig_batch(events)  # type: ignore[arg-type]

    bundle.store.record_events_batch = _slow_batch  # type: ignore[method-assign]
    try:
        for idx in range(2):
            svc._schedule_event(
                CacheEventRecord(
                    project_id=proj,
                    account_id=acct,
                    operation=UsageOperation.SEARCH.value,
                    provider="exa",
                    tier=CacheHitTier.EXACT,
                    hit=True,
                    lookup_ms=1.0,
                    query_preview=f"q{idx}",
                    observed_at=now,
                )
            )
        # Wake the single flush loop immediately so it acquires _flush_lock and pauses mid-write
        svc._flush_wakeup.set()
        await asyncio.wait_for(write_entered.wait(), timeout=2.0)

        flush_waiter = asyncio.create_task(svc.flush_touches())
        await asyncio.sleep(0.02)
        assert not flush_waiter.done(), "flush_touches() returned before in-flight commit finished"

        release_write.set()
        await asyncio.wait_for(flush_waiter, timeout=2.0)
        metrics = await bundle.store.get_metrics(
            project_id=proj,
            account_id=acct,
            window_hours=24,
            max_cache_bytes=10_000_000,
            max_entries=100,
            active_backend=EffectiveCachePolicy().backend,
            active_retrieval_mode=EffectiveCachePolicy().retrieval_mode,
            embedding_fingerprint=None,
            now=now,
        )
        assert metrics.total_hits == 2
    finally:
        release_write.set()
        await svc.aclose()


async def test_telemetry_aclose_mid_write_persists_batch_and_blocks_post_close_orphan(
    tmp_path: Path,
) -> None:
    from sqlalchemy import text

    from tests.fixtures.execution import seed_execution_project

    cache_db = tmp_path / "aclose_cache.db"
    usage_db = tmp_path / "aclose_usage.db"
    repo = await SQLiteRepository.open(usage_db)
    bundle = open_sqlite_cache_bundle(cache_db)
    svc = CacheService(bundle, repository=repo)
    acct = uuid4()
    attr = await seed_execution_project(repo)
    now = datetime.now(UTC)

    write_entered = asyncio.Event()
    release_write = asyncio.Event()
    orig_batch = bundle.store.record_events_batch

    async def _paused_batch(events: object) -> None:
        write_entered.set()
        await release_write.wait()
        await orig_batch(events)  # type: ignore[arg-type]

    bundle.store.record_events_batch = _paused_batch  # type: ignore[method-assign]
    for idx in range(3):
        svc._schedule_hit_telemetry(
            usage=UsageEvent(
                provider="exa",
                operation=UsageOperation.SEARCH,
                units=Decimal("0"),
                unit_kind=UnitKind.FREE,
                display_unit="free",
                observed_at=now,
            ),
            attribution=attr,
            event=CacheEventRecord(
                project_id=attr.project_id,
                account_id=acct,
                operation=UsageOperation.SEARCH.value,
                provider="exa",
                tier=CacheHitTier.EXACT,
                hit=True,
                lookup_ms=1.0,
                query_preview=f"aclose-q-{idx}",
                observed_at=now,
            ),
        )
    svc._flush_wakeup.set()
    await asyncio.wait_for(write_entered.wait(), timeout=2.0)

    close_task = asyncio.create_task(svc.aclose())
    await asyncio.sleep(0.02)
    assert not close_task.done(), "aclose() must await active DB write, not cancel it"
    release_write.set()
    await asyncio.wait_for(close_task, timeout=2.0)

    # Scheduling after aclose() must not spawn an orphan flush task
    svc._schedule_event(
        CacheEventRecord(
            project_id=attr.project_id,
            account_id=acct,
            operation=UsageOperation.SEARCH.value,
            provider="exa",
            tier=CacheHitTier.EXACT,
            hit=True,
            lookup_ms=1.0,
            observed_at=now,
        )
    )
    assert svc._flush_task is None
    assert svc._flush_scheduled is False

    # Re-open cache DB and inspect usage DB to verify 100% durability
    verify_bundle = open_sqlite_cache_bundle(cache_db)
    try:
        metrics = await verify_bundle.store.get_metrics(
            project_id=attr.project_id,
            account_id=acct,
            window_hours=24,
            max_cache_bytes=10_000_000,
            max_entries=100,
            active_backend=EffectiveCachePolicy().backend,
            active_retrieval_mode=EffectiveCachePolicy().retrieval_mode,
            embedding_fingerprint=None,
            now=now,
        )
        assert metrics.total_hits == 3
        async with repo.session() as session:
            usage_cnt = (
                await session.execute(
                    text("SELECT COUNT(*) FROM usage_events WHERE project_id = :pid"),
                    {"pid": str(attr.project_id)},
                )
            ).scalar_one()
        assert usage_cnt == 3
    finally:
        await verify_bundle.aclose()
        await repo.close()


async def test_l2_singleflight_isolates_no_cache_and_cross_project_semantic_policy(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    acct, proj_a, proj_b = uuid4(), uuid4(), uuid4()
    attr_a = ExecutionAttribution(project_id=proj_a, actor_type=ActorType.HUMAN, actor_id=uuid4())
    attr_b = ExecutionAttribution(project_id=proj_b, actor_type=ActorType.HUMAN, actor_id=uuid4())

    cached_resp = _search_response("cached anchor query", count=2)
    cached_entry = ExactCacheEntry(
        cache_key="k-l2-anchor",
        scope=f"account:{acct}",
        project_id=proj_a,
        account_id=acct,
        operation=UsageOperation.SEARCH.value,
        provider="brave",
        normalized_query="cached anchor query",
        raw_query="cached anchor query",
        context_hash="ctx",
        cached_limit=5,
        payload_json=cached_resp.model_dump_json(),
        payload_bytes=128,
        category=CacheVolatilityTier.EVERGREEN,
        created_at=now - timedelta(hours=2),
        expires_at=now + timedelta(hours=22),
        last_accessed_at=now - timedelta(hours=1),
    )

    l2_entered = asyncio.Event()
    l2_release = asyncio.Event()

    class _PausedL2Engine(SemanticEngineHook):
        async def lookup(
            self,
            *,
            request: SearchRequest,
            policy: EffectiveCachePolicy,
            decision: CachePolicyDecision,
            context_hash: str,
            now: datetime,
        ) -> tuple[SemanticLookupOutcome | None, float]:
            del request, policy, decision, context_hash, now
            l2_entered.set()
            await l2_release.wait()
            return (
                SemanticLookupOutcome(
                    entry=cached_entry,
                    tier=CacheHitTier.SEMANTIC,
                    similarity=0.95,
                    model_inference_ms=40.0,
                ),
                40.0,
            )

    bundle = open_sqlite_cache_bundle(tmp_path / "l2_iso.db")
    svc = CacheService(bundle, semantic_engine=_PausedL2Engine(), clock=lambda: now)
    sem_on = EffectiveCachePolicy(
        cache_enabled=True,
        cache_semantic_enabled=True,
        cache_scope=CacheScope.ACCOUNT,
        retrieval_mode=CacheRetrievalMode.HYBRID,
        lookup_timeout_ms=2000,
    )
    sem_off = sem_on.model_copy(update={"cache_semantic_enabled": False})
    upstream_calls = 0

    async def _fresh_upstream() -> SearchResponse:
        nonlocal upstream_calls
        upstream_calls += 1
        return _search_response("fresh live result", count=1)

    try:
        # Start normal semantic caller (blocks mid-L2)
        t_normal = asyncio.create_task(
            svc.execute_search(
                SearchRequest(query="shared paraphrase query", limit=2),
                policy=sem_on,
                account_id=acct,
                attribution=attr_a,
                provider_key="brave",
                upstream=_fresh_upstream,
            )
        )
        await asyncio.wait_for(l2_entered.wait(), timeout=2.0)

        # 1) Concurrent Project B with cache_semantic_enabled=False under ACCOUNT scope
        #    MUST NOT coalesce onto Project A's paused L2 flight (hits upstream & writes L1).
        proj_b_resp = await svc.execute_search(
            SearchRequest(query="shared paraphrase query", limit=2),
            policy=sem_off,
            account_id=acct,
            attribution=attr_b,
            provider_key="brave",
            upstream=_fresh_upstream,
        )
        assert proj_b_resp.cache is not None
        assert proj_b_resp.cache.cached is False
        assert proj_b_resp.cache.tier is CacheHitTier.MISS
        assert upstream_calls == 1

        # 2) Concurrent brave.no_cache=True caller MUST bypass BOTH the freshly written
        #    L1 entry and Project A's paused L2 flight, calling upstream directly.
        no_cache_resp = await svc.execute_search(
            SearchRequest(
                query="shared paraphrase query",
                limit=2,
                provider_options=SearchProviderOptions(brave=BraveSearchOptions(no_cache=True)),
            ),
            policy=sem_on,
            account_id=acct,
            attribution=attr_a,
            provider_key="brave",
            upstream=_fresh_upstream,
        )
        assert no_cache_resp.cache is not None
        assert no_cache_resp.cache.cached is False
        assert no_cache_resp.cache.tier is CacheHitTier.BYPASS
        assert upstream_calls == 2

        l2_release.set()
        normal_resp = await asyncio.wait_for(t_normal, timeout=2.0)
        assert normal_resp.cache is not None
        assert normal_resp.cache.cached is True
        assert normal_resp.cache.tier is CacheHitTier.SEMANTIC

        # 3) Distinct semantic thresholds produce distinct L2 flight keys
        decision = CachePolicyDecision(
            allow_read=True,
            allow_write=True,
            allow_semantic=True,
            read_scopes=(f"account:{acct}",),
            write_scope=f"account:{acct}",
            category=CacheVolatilityTier.SEMI_STATIC,
            effective_ttl_seconds=600,
        )
        key_loose = _l2_flight_key(
            project_id=proj_a,
            write_key="wk",
            decision=decision,
            policy=sem_on.model_copy(update={"cache_similarity_threshold": 0.80}),
            limit=2,
        )
        key_strict = _l2_flight_key(
            project_id=proj_a,
            write_key="wk",
            decision=decision,
            policy=sem_on.model_copy(update={"cache_similarity_threshold": 0.96}),
            limit=2,
        )
        assert key_loose != key_strict
    finally:
        l2_release.set()
        await svc.aclose()


async def test_miss_lookup_ms_excludes_upstream_follower_infer_ms_bounded_and_single_span(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    import time
    from contextlib import contextmanager
    from typing import Any

    from polyweb.services import cache_service as cache_service_mod

    span_names: list[str] = []

    class _SpyObs:
        @contextmanager
        def span(self, name: str, **_kwargs: Any) -> Any:
            span_names.append(name)
            yield None

        def current_trace_id(self) -> str | None:
            return None

        def annotate_root(self, _attrs: Any) -> None:
            return None

    spy_obs = _SpyObs()
    monkeypatch.setattr(cache_service_mod, "current_observability", lambda: spy_obs)  # type: ignore[attr-defined]

    now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    acct, proj = uuid4(), uuid4()
    attr = ExecutionAttribution(project_id=proj, actor_type=ActorType.HUMAN, actor_id=uuid4())
    cached_resp = _search_response("semantic target", count=2)
    cached_entry = ExactCacheEntry(
        cache_key="k-sem-target",
        scope=f"account:{acct}",
        project_id=proj,
        account_id=acct,
        operation=UsageOperation.SEARCH.value,
        provider="exa",
        normalized_query="semantic target",
        raw_query="semantic target",
        context_hash="ctx",
        cached_limit=5,
        payload_json=cached_resp.model_dump_json(),
        payload_bytes=128,
        category=CacheVolatilityTier.EVERGREEN,
        created_at=now - timedelta(minutes=5),
        expires_at=now + timedelta(hours=1),
        last_accessed_at=now - timedelta(minutes=1),
    )

    class _SwitchableL2(SemanticEngineHook):
        def __init__(self) -> None:
            self.return_hit = False

        async def lookup(
            self,
            *,
            request: SearchRequest,
            policy: EffectiveCachePolicy,
            decision: CachePolicyDecision,
            context_hash: str,
            now: datetime,
        ) -> tuple[SemanticLookupOutcome | None, float]:
            del request, policy, decision, context_hash, now
            if not self.return_hit:
                await asyncio.sleep(0.005)
                return None, 5.0
            await asyncio.sleep(0.06)
            return (
                SemanticLookupOutcome(
                    entry=cached_entry,
                    tier=CacheHitTier.SEMANTIC,
                    similarity=0.95,
                    model_inference_ms=60.0,
                ),
                60.0,
            )

    l2 = _SwitchableL2()
    bundle = open_sqlite_cache_bundle(tmp_path / "metrics_spans.db")
    svc = CacheService(bundle, semantic_engine=l2, clock=lambda: now)
    policy = EffectiveCachePolicy(
        cache_enabled=True,
        cache_semantic_enabled=True,
        retrieval_mode=CacheRetrievalMode.HYBRID,
        lookup_timeout_ms=2000,
    )

    async def _slow_upstream() -> SearchResponse:
        await asyncio.sleep(0.12)
        return _search_response("miss query", count=2)

    try:
        # 1) Semantic miss with 120ms upstream: emits EXACTLY 1 CACHE_LOOKUP span and
        #    records lookup_ms < 50ms (strictly excluding 120ms upstream_ms!)
        span_names.clear()
        miss_resp = await svc.execute_search(
            SearchRequest(query="cold miss query", limit=2),
            policy=policy,
            account_id=acct,
            attribution=attr,
            provider_key="exa",
            upstream=_slow_upstream,
        )
        assert miss_resp.cache is not None and miss_resp.cache.cached is False
        assert span_names.count(TraceSpanName.CACHE_LOOKUP) == 1
        await svc.flush_touches()
        m = await bundle.store.get_metrics(
            project_id=proj,
            account_id=acct,
            window_hours=24,
            max_cache_bytes=policy.max_cache_bytes,
            max_entries=policy.max_entries,
            active_backend=policy.backend,
            active_retrieval_mode=policy.retrieval_mode,
            embedding_fingerprint=None,
            now=now,
        )
        assert m.avg_miss_latency_ms >= 100.0
        assert m.avg_passthrough_ms < 50.0, (
            f"avg_passthrough_ms polluted by upstream_ms: {m.avg_passthrough_ms}"
        )

        # 2) Coalesced L2 semantic hit: late follower wall_ms (~35ms) < leader infer_ms (60ms),
        #    follower reports model_inference_ms=None (0.0 <= wall_ms) and 1 span per request
        l2.return_hit = True
        span_names.clear()

        async def _timed_call(delay_before: float) -> tuple[SearchResponse, float]:
            if delay_before > 0:
                await asyncio.sleep(delay_before)
            t0 = time.perf_counter()
            resp = await svc.execute_search(
                SearchRequest(query="paraphrase of semantic target", limit=2),
                policy=policy,
                account_id=acct,
                attribution=attr,
                provider_key="exa",
                upstream=_slow_upstream,
            )
            return resp, (time.perf_counter() - t0) * 1000.0

        (leader_resp, leader_wall), (follower_resp, follower_wall) = await asyncio.gather(
            _timed_call(0.0),
            _timed_call(0.025),
        )
        assert leader_resp.cache is not None and leader_resp.cache.cached is True
        assert follower_resp.cache is not None and follower_resp.cache.cached is True
        assert leader_resp.cache.model_inference_ms is not None
        assert leader_resp.cache.model_inference_ms <= leader_wall + 5.0
        assert follower_resp.cache.model_inference_ms is None
        assert (follower_resp.cache.model_inference_ms or 0.0) <= follower_wall
        # 2 requests -> 2 CACHE_LOOKUP spans total (exactly 1 per request, never 2 per request)
        assert span_names.count(TraceSpanName.CACHE_LOOKUP) == 2
    finally:
        await svc.aclose()


async def test_recheck_l1_exact_corrupt_json_fails_open_to_upstream(tmp_path: Path) -> None:
    svc = CacheService(open_sqlite_cache_bundle(tmp_path / "recheck-corrupt.db"))
    try:
        project_id = uuid4()
        account_id = uuid4()
        now = datetime(2026, 12, 11, 12, 0, 0, tzinfo=UTC)
        corrupt_entry = ExactCacheEntry(
            cache_key="k-corrupt",
            scope=f"project:{project_id}",
            project_id=project_id,
            account_id=account_id,
            operation="search",
            provider="tavily",
            normalized_query="corrupt payload test",
            raw_query="corrupt payload test",
            context_hash="ctx-1",
            cached_limit=5,
            payload_json="{not-valid-json",
            payload_bytes=15,
            category=CacheVolatilityTier.SEMI_STATIC,
            created_at=now,
            expires_at=now + timedelta(hours=1),
            last_accessed_at=now,
        )
        await svc.bundle.store.put_exact(corrupt_entry)

        recheck = await svc._recheck_l1_exact(
            scopes=(f"project:{project_id}",),
            keys_by_scope={f"project:{project_id}": "k-corrupt"},
            now=now,
            min_limit=3,
            timeout_ms=500,
        )
        assert recheck is None
    finally:
        await svc.aclose()


async def test_double_checked_l1_recheck_prevents_second_upstream_after_slow_l2(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    acct, proj = uuid4(), uuid4()
    attr = ExecutionAttribution(project_id=proj, actor_type=ActorType.HUMAN, actor_id=uuid4())
    bundle = open_sqlite_cache_bundle(tmp_path / "dcl.db")
    upstream_calls = 0

    class _PopulateL1DuringL2(SemanticEngineHook):
        async def lookup(
            self,
            *,
            request: SearchRequest,
            policy: EffectiveCachePolicy,
            decision: CachePolicyDecision,
            context_hash: str,
            now: datetime,
        ) -> tuple[SemanticLookupOutcome | None, float]:
            from polyweb.services.cache_policy import exact_search_key, normalize_query

            key = exact_search_key(
                scope=decision.write_scope,
                normalized_query=normalize_query(request.query),
                context_hash=context_hash,
            )
            payload = _search_response(request.query, count=2).model_dump_json()
            await bundle.store.put_exact(
                ExactCacheEntry(
                    cache_key=key,
                    scope=decision.write_scope,
                    project_id=proj,
                    account_id=acct,
                    operation=UsageOperation.SEARCH.value,
                    provider="exa",
                    normalized_query=normalize_query(request.query),
                    raw_query=request.query,
                    context_hash=context_hash,
                    cached_limit=5,
                    payload_json=payload,
                    payload_bytes=len(payload),
                    category=CacheVolatilityTier.SEMI_STATIC,
                    created_at=now,
                    expires_at=now + timedelta(minutes=10),
                    last_accessed_at=now,
                )
            )
            return None, 4.0

    svc = CacheService(bundle, semantic_engine=_PopulateL1DuringL2(), clock=lambda: now)
    policy = EffectiveCachePolicy(
        cache_enabled=True,
        cache_semantic_enabled=True,
        retrieval_mode=CacheRetrievalMode.HYBRID,
        lookup_timeout_ms=2000,
    )

    async def _should_not_run() -> SearchResponse:
        nonlocal upstream_calls
        upstream_calls += 1
        return _search_response("unexpected upstream", count=1)

    try:
        resp = await svc.execute_search(
            SearchRequest(query="late burst arrival", limit=2),
            policy=policy,
            account_id=acct,
            attribution=attr,
            provider_key="exa",
            upstream=_should_not_run,
        )
        assert upstream_calls == 0
        assert resp.cache is not None
        assert resp.cache.cached is True
        assert resp.cache.tier is CacheHitTier.EXACT
    finally:
        await svc.aclose()
