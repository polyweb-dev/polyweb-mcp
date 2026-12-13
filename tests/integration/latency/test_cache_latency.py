"""Offline integration latency gate proving < 30 ms cache hit overhead."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from pydantic import AnyHttpUrl

from polyweb.models.cache import CacheHitTier, EffectiveCachePolicy
from polyweb.models.contracts import (
    FetchedDocument,
    FetchRequest,
    FetchResponse,
    SearchRequest,
    SearchResponse,
    SearchResult,
)
from polyweb.models.observability import ActorType, ExecutionAttribution
from polyweb.persistence.cache.sqlite_store import SQLiteCacheStore
from polyweb.services.cache_service import CacheService
from polyweb.services.cache_telemetry import CacheTelemetryBatcher
from tests.fixtures.latency import percentile

_BUDGET_MS = 30.0
_RRF_QUERY = "what is reciprocal rank fusion algorithm"
_ASYNCIO_URL = "https://docs.example.com/asyncio"


def _search_resp(query: str) -> SearchResponse:
    return SearchResponse(
        provider="tavily",
        query=query,
        results=[
            SearchResult(
                title="Reciprocal Rank Fusion Guide",
                url=AnyHttpUrl("https://docs.example.com/rrf"),
                snippet="Reciprocal rank fusion combines ranked lists deterministically.",
                score=0.92,
                published_at=datetime(2025, 5, 1, tzinfo=UTC),
            )
        ],
    )


def _fetch_resp(url: str) -> FetchResponse:
    return FetchResponse(
        provider="exa",
        document=FetchedDocument(
            url=AnyHttpUrl(url),
            title="Asyncio Guide",
            content="Python asyncio documentation content.",
            fetched_at=datetime(2026, 12, 10, 12, 0, tzinfo=UTC),
        ),
    )


async def _measure_calls[T](
    count: int, call: Callable[[], Awaitable[T]]
) -> tuple[list[float], list[T]]:
    latencies: list[float] = []
    responses: list[T] = []
    for _ in range(count):
        started = time.perf_counter()
        responses.append(await call())
        latencies.append((time.perf_counter() - started) * 1000.0)
    return latencies, responses


async def test_l1_exact_search_and_l3_url_fetch_hits_stay_under_30ms_p95(tmp_path: Path) -> None:
    store = SQLiteCacheStore(tmp_path / "polyweb-cache.db")
    telemetry = CacheTelemetryBatcher(event_sink=store, touch_sink=store)
    service = CacheService(store, telemetry=telemetry)
    policy = EffectiveCachePolicy(cache_enabled=True, cache_ttl_seconds=600)
    account_id, project_id = uuid4(), uuid4()
    attr = ExecutionAttribution(project_id=project_id, actor_type=ActorType.HUMAN, actor_id=uuid4())
    search_calls = fetch_calls = 0

    async def _search_up() -> SearchResponse:
        nonlocal search_calls
        search_calls += 1
        await asyncio.sleep(0.08)
        return _search_resp(_RRF_QUERY)

    async def _fetch_up() -> FetchResponse:
        nonlocal fetch_calls
        fetch_calls += 1
        await asyncio.sleep(0.08)
        return _fetch_resp(_ASYNCIO_URL)

    sreq = SearchRequest(query=_RRF_QUERY, limit=5)
    freq = FetchRequest(url=AnyHttpUrl(_ASYNCIO_URL))

    async def _search() -> SearchResponse:
        return await service.execute_search(
            sreq,
            policy=policy,
            account_id=account_id,
            attribution=attr,
            provider_key="tavily",
            upstream=_search_up,
        )

    async def _fetch() -> FetchResponse:
        return await service.execute_fetch(
            freq,
            policy=policy,
            account_id=account_id,
            attribution=attr,
            provider_key="exa",
            upstream=_fetch_up,
        )

    try:
        cold_search = await _search()
        assert cold_search.cache is not None and cold_search.cache.cached is False
        l1_ms, l1_hits = await _measure_calls(30, _search)
        assert search_calls == 1
        assert percentile(sorted(l1_ms), 95.0) < _BUDGET_MS
        assert all(
            h.cache is not None and h.cache.cached and h.cache.tier is CacheHitTier.EXACT
            for h in l1_hits
        )

        cold_fetch = await _fetch()
        assert cold_fetch.cache is not None and cold_fetch.cache.cached is False
        l3_ms, l3_hits = await _measure_calls(30, _fetch)
        assert fetch_calls == 1
        assert percentile(sorted(l3_ms), 95.0) < _BUDGET_MS
        assert all(
            h.cache is not None and h.cache.cached and h.cache.tier is CacheHitTier.URL
            for h in l3_hits
        )

        await telemetry.flush()
        snap = await store.get_metrics_snapshot(scope=f"project:{account_id}:{project_id}")
        assert snap.total_lookups == 62 and snap.total_hits == 60
    finally:
        await service.aclose()


async def test_singleflight_stampede_50_concurrent_calls_single_upstream(tmp_path: Path) -> None:
    service = CacheService(SQLiteCacheStore(tmp_path / "polyweb-cache.db"))
    policy = EffectiveCachePolicy(cache_enabled=True, cache_ttl_seconds=600)
    account_id, project_id = uuid4(), uuid4()
    attr = ExecutionAttribution(project_id=project_id, actor_type=ActorType.HUMAN, actor_id=uuid4())
    upstream_calls = 0

    async def _slow_up() -> SearchResponse:
        nonlocal upstream_calls
        upstream_calls += 1
        await asyncio.sleep(0.06)
        return _search_resp("singleflight burst test query")

    req = SearchRequest(query="singleflight burst test query", limit=5)
    try:
        results = await asyncio.gather(
            *(
                service.execute_search(
                    req,
                    policy=policy,
                    account_id=account_id,
                    attribution=attr,
                    provider_key="tavily",
                    upstream=_slow_up,
                )
                for _ in range(50)
            )
        )
        assert len(results) == 50
        assert all(len(r.results) == 1 for r in results)
        assert upstream_calls == 1
    finally:
        await service.aclose()
