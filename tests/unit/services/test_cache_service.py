"""Unit tests for CacheService L1 exact, L3 URL, singleflight, fail-open, and purge."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from polyweb.models.cache import (
    CacheHitTier,
    CachePolicyDecision,
    CacheScope,
    DocumentCacheEntry,
    EffectiveCachePolicy,
)
from polyweb.models.contracts import (
    FetchedDocument,
    FetchRequest,
    FetchResponse,
    SearchRequest,
    SearchResponse,
    SearchResult,
    UnitKind,
    UsageEvent,
    UsageOperation,
)
from polyweb.models.observability import ActorType, ExecutionAttribution
from polyweb.persistence.cache.factory import open_sqlite_cache_bundle
from polyweb.services.cache_service import CacheService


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
