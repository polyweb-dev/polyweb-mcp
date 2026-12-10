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

    bundle.exact.get_exact = broken_get  # type: ignore[method-assign]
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
