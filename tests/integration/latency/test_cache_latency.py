"""Offline integration latency tests proving < 30 ms Polyweb pass-through overhead with caching.

Covers:
  - L1 exact search hits (p95 < 30 ms, single upstream call)
  - L3 canonical URL fetch hits (p95 < 30 ms, single upstream call)
  - 50-way concurrent singleflight stampede coalescing (exactly 1 upstream call)
  - L2 semantic/hybrid cache hits discounting simulated embedding + reranking
    inference time (p95 wall_ms - model_inference_ms < 30 ms)
"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest

from polyweb.adapters.cache_classifier import SystemOneMockClassifier
from polyweb.models.cache import (
    CacheHitTier,
    CacheRetrievalMode,
    CacheVolatilityTier,
    ClassifierBackendKind,
    EffectiveCachePolicy,
    EmbeddingBackendKind,
    RerankBackendKind,
)
from polyweb.models.contracts import (
    FetchedDocument,
    FetchRequest,
    FetchResponse,
    SearchRequest,
    SearchResponse,
    SearchResult,
)
from polyweb.models.observability import ActorType, ExecutionAttribution
from polyweb.persistence.cache.factory import open_sqlite_cache_bundle
from polyweb.services.cache_semantic import SemanticCacheEngine
from polyweb.services.cache_service import CacheService


def _p95(values: Sequence[float]) -> float:
    ordered = sorted(values)
    idx = min(len(ordered) - 1, round(0.95 * (len(ordered) - 1)))
    return ordered[idx]


async def _drain_background(service: CacheService) -> None:
    """Deterministically await all spawned background indexing tasks (no fixed sleep)."""

    while service._background_tasks:
        await asyncio.gather(*list(service._background_tasks), return_exceptions=True)


class _DelayedEmbedder:
    """Deterministic unit-norm embedder simulating 35 ms model inference."""

    def __init__(self, delay_s: float = 0.035) -> None:
        self._delay_s = delay_s

    async def embed_batch(
        self, texts: Sequence[str], *, dimensions: int | None = None
    ) -> list[list[float]]:
        return [await self.embed_one(t, dimensions=dimensions) for t in texts]

    async def embed_one(self, text: str, *, dimensions: int | None = None) -> list[float]:
        await asyncio.sleep(self._delay_s)
        lower = text.lower()
        if "fusion" in lower or "rrf" in lower:
            # Original query gets [1, 0, 0, 0]; paraphrases get ~0.91 cosine (gray zone -> rerank)
            vec = [1.0, 0.0, 0.0, 0.0] if "algorithm" in lower else [0.91, 0.415, 0.0, 0.0]
        else:
            vec = [0.0, 0.0, 1.0, 0.0]
        if dimensions is not None and len(vec) < dimensions:
            vec = [*vec, *([0.0] * (dimensions - len(vec)))]
        norm = math.sqrt(sum(x * x for x in vec))
        return [x / norm for x in vec] if norm > 0 else vec

    async def probe(
        self, *, configured_dimensions: int | None = None
    ) -> tuple[bool, int | None, str]:
        del configured_dimensions
        return True, 64, "delayed-stub"

    async def aclose(self) -> None:
        return None


class _DelayedReranker:
    """Deterministic reranker simulating 25 ms cross-encoder inference."""

    def __init__(self, delay_s: float = 0.025) -> None:
        self._delay_s = delay_s

    async def score_pairs(self, query: str, texts: Sequence[str]) -> list[float]:
        await asyncio.sleep(self._delay_s)
        return [
            0.94 if ("fusion" in query.lower() and "fusion" in t.lower()) else 0.1 for t in texts
        ]

    async def score_equivalence(self, incoming_query: str, cached_query: str) -> float:
        await asyncio.sleep(self._delay_s)
        return (
            0.94
            if ("fusion" in incoming_query.lower() and "fusion" in cached_query.lower())
            else 0.1
        )

    async def probe(self) -> tuple[bool, str]:
        return True, "delayed-stub"

    async def aclose(self) -> None:
        return None


def _sample_search_response(query: str) -> SearchResponse:
    return SearchResponse(
        provider="tavily",
        query=query,
        results=[
            SearchResult(
                title="Reciprocal Rank Fusion Guide",
                url="https://docs.example.com/rrf",
                snippet="Reciprocal rank fusion combines multiple ranked lists cleanly.",
                score=0.92,
                published_at=datetime(2025, 5, 1, tzinfo=UTC),
            )
        ],
    )


def _sample_fetch_response(url: str) -> FetchResponse:
    return FetchResponse(
        provider="exa",
        document=FetchedDocument(
            url=url,
            title="Asyncio Guide",
            content="Python asyncio documentation content.",
            fetched_at=datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC),
        ),
    )


@pytest.mark.asyncio
async def test_l1_exact_search_and_l3_url_fetch_hits_stay_under_30ms_p95(tmp_path: Path) -> None:
    bundle = open_sqlite_cache_bundle(tmp_path / "polyweb-cache.db")
    service = CacheService(bundle)
    policy = EffectiveCachePolicy(cache_enabled=True, cache_ttl_seconds=600)
    account_id = uuid4()
    project_id = uuid4()
    attribution = ExecutionAttribution(
        project_id=project_id, actor_type=ActorType.HUMAN, actor_id=uuid4()
    )
    search_calls = 0
    fetch_calls = 0

    async def _search_upstream() -> SearchResponse:
        nonlocal search_calls
        search_calls += 1
        await asyncio.sleep(0.08)
        return _sample_search_response("what is reciprocal rank fusion")

    async def _fetch_upstream() -> FetchResponse:
        nonlocal fetch_calls
        fetch_calls += 1
        await asyncio.sleep(0.08)
        return _sample_fetch_response("https://docs.example.com/asyncio")

    try:
        req = SearchRequest(query="what is reciprocal rank fusion", limit=5)
        first = await service.execute_search(
            req,
            policy=policy,
            account_id=account_id,
            attribution=attribution,
            provider_key="tavily",
            upstream=_search_upstream,
        )
        assert first.cache is not None and first.cache.cached is False
        assert search_calls == 1

        l1_times: list[float] = []
        for _ in range(30):
            t0 = time.perf_counter()
            hit = await service.execute_search(
                req,
                policy=policy,
                account_id=account_id,
                attribution=attribution,
                provider_key="tavily",
                upstream=_search_upstream,
            )
            l1_times.append((time.perf_counter() - t0) * 1000.0)
            assert hit.cache is not None and hit.cache.cached is True
            assert hit.cache.tier is CacheHitTier.EXACT
        assert search_calls == 1
        assert _p95(l1_times) < 30.0, f"L1 exact search p95={_p95(l1_times):.2f}ms"

        freq = FetchRequest(url="https://docs.example.com/asyncio")
        first_f = await service.execute_fetch(
            freq,
            policy=policy,
            account_id=account_id,
            attribution=attribution,
            provider_key="exa",
            upstream=_fetch_upstream,
        )
        assert first_f.cache is not None and first_f.cache.cached is False
        assert fetch_calls == 1

        l3_times: list[float] = []
        for _ in range(30):
            t0 = time.perf_counter()
            hit_f = await service.execute_fetch(
                freq,
                policy=policy,
                account_id=account_id,
                attribution=attribution,
                provider_key="exa",
                upstream=_fetch_upstream,
            )
            l3_times.append((time.perf_counter() - t0) * 1000.0)
            assert hit_f.cache is not None and hit_f.cache.cached is True
            assert hit_f.cache.tier is CacheHitTier.URL
        assert fetch_calls == 1
        assert _p95(l3_times) < 30.0, f"L3 URL fetch p95={_p95(l3_times):.2f}ms"
    finally:
        await service.aclose()


@pytest.mark.asyncio
async def test_singleflight_stampede_50_concurrent_calls_single_upstream(tmp_path: Path) -> None:
    bundle = open_sqlite_cache_bundle(tmp_path / "polyweb-cache.db")
    service = CacheService(bundle)
    policy = EffectiveCachePolicy(cache_enabled=True, cache_ttl_seconds=600)
    account_id = uuid4()
    project_id = uuid4()
    attribution = ExecutionAttribution(
        project_id=project_id, actor_type=ActorType.HUMAN, actor_id=uuid4()
    )
    upstream_calls = 0

    async def _slow_upstream() -> SearchResponse:
        nonlocal upstream_calls
        upstream_calls += 1
        await asyncio.sleep(0.06)
        return _sample_search_response("singleflight burst test query")

    try:
        req = SearchRequest(query="singleflight burst test query", limit=5)
        results = await asyncio.gather(
            *(
                service.execute_search(
                    req,
                    policy=policy,
                    account_id=account_id,
                    attribution=attribution,
                    provider_key="tavily",
                    upstream=_slow_upstream,
                )
                for _ in range(50)
            )
        )
        assert len(results) == 50
        assert all(len(r.results) == 1 for r in results)
        assert upstream_calls == 1, f"Expected singleflight=1, got {upstream_calls}"
    finally:
        await service.aclose()


@pytest.mark.asyncio
async def test_semantic_hybrid_hit_passthrough_under_30ms_discounting_model_inference(
    tmp_path: Path,
) -> None:
    bundle = open_sqlite_cache_bundle(tmp_path / "polyweb-cache.db")
    embedder = _DelayedEmbedder(delay_s=0.035)
    reranker = _DelayedReranker(delay_s=0.025)
    engine = SemanticCacheEngine(
        bundle,
        embedding_override=embedder,
        reranker_override=reranker,
        classifier_override=SystemOneMockClassifier(),
    )
    service = CacheService(bundle, semantic_engine=engine)
    policy = EffectiveCachePolicy(
        cache_enabled=True,
        cache_semantic_enabled=True,
        retrieval_mode=CacheRetrievalMode.HYBRID,
        embedding_backend=EmbeddingBackendKind.TEI,
        embedding_model="mock-embed-64d",
        embedding_dimensions=64,
        rerank_backend=RerankBackendKind.TEI,
        rerank_model="mock-rerank",
        classifier_backend=ClassifierBackendKind.SYSTEMONE_MOCK,
        cache_ttl_seconds=600,
        cache_similarity_threshold=0.85,
        cache_fast_accept_threshold=0.95,
        cache_rerank_verify=True,
        cache_rerank_threshold=0.72,
    )
    account_id = uuid4()
    project_id = uuid4()
    attribution = ExecutionAttribution(
        project_id=project_id, actor_type=ActorType.HUMAN, actor_id=uuid4()
    )
    upstream_calls = 0

    async def _upstream() -> SearchResponse:
        nonlocal upstream_calls
        upstream_calls += 1
        return _sample_search_response("what is reciprocal rank fusion algorithm")

    try:
        await service.execute_search(
            SearchRequest(query="what is reciprocal rank fusion algorithm", limit=5),
            policy=policy,
            account_id=account_id,
            attribution=attribution,
            provider_key="tavily",
            upstream=_upstream,
        )
        # Wait deterministically for background vector indexing + SystemOne classification
        await _drain_background(service)
        assert upstream_calls == 1

        passthrough_times: list[float] = []
        paraphrase_words = (
            "overview",
            "summary",
            "explanation",
            "guide",
            "primer",
            "mechanics",
            "details",
            "walkthrough",
            "concept",
            "formula",
            "design",
            "behavior",
            "intuition",
            "method",
            "notes",
        )
        paraphrases = [
            f"describe how reciprocal rank fusion works {word}" for word in paraphrase_words
        ]
        for q in paraphrases:
            t0 = time.perf_counter()
            hit = await service.execute_search(
                SearchRequest(query=q, limit=5),
                policy=policy,
                account_id=account_id,
                attribution=attribution,
                provider_key="tavily",
                upstream=_upstream,
            )
            wall_ms = (time.perf_counter() - t0) * 1000.0
            assert hit.cache is not None and hit.cache.cached is True
            assert hit.cache.tier in (CacheHitTier.HYBRID, CacheHitTier.SEMANTIC)
            assert hit.cache.category in (
                CacheVolatilityTier.EVERGREEN,
                CacheVolatilityTier.SEMI_STATIC,
            )
            inf_ms = float(hit.cache.model_inference_ms or 0.0)
            assert inf_ms >= 55.0, (
                f"Expected simulated embed (35ms) + rerank (25ms) >= 55 ms, got {inf_ms}"
            )
            passthrough_times.append(max(0.0, wall_ms - inf_ms))
        assert upstream_calls == 1
        assert _p95(passthrough_times) < 30.0, (
            f"Semantic/hybrid pass-through p95={_p95(passthrough_times):.2f}ms exceeded 30ms budget"
        )
    finally:
        await service.aclose()


@pytest.mark.asyncio
async def test_singleflight_coalesces_concurrent_semantic_lookup_and_batches_telemetry(
    tmp_path: Path,
) -> None:
    bundle = open_sqlite_cache_bundle(tmp_path / "polyweb-cache.db")
    embedder = _DelayedEmbedder(delay_s=0.035)
    reranker = _DelayedReranker(delay_s=0.025)
    embed_calls = 0
    orig_embed = embedder.embed_one

    async def _counting_embed(text: str, *, dimensions: int | None = None) -> list[float]:
        nonlocal embed_calls
        embed_calls += 1
        return await orig_embed(text, dimensions=dimensions)

    embedder.embed_one = _counting_embed  # type: ignore[method-assign]
    engine = SemanticCacheEngine(
        bundle,
        embedding_override=embedder,
        reranker_override=reranker,
        classifier_override=SystemOneMockClassifier(),
    )
    service = CacheService(bundle, semantic_engine=engine)
    policy = EffectiveCachePolicy(
        cache_enabled=True,
        cache_semantic_enabled=True,
        retrieval_mode=CacheRetrievalMode.HYBRID,
        embedding_backend=EmbeddingBackendKind.TEI,
        embedding_model="mock-embed-64d",
        embedding_dimensions=64,
        rerank_backend=RerankBackendKind.TEI,
        rerank_model="mock-rerank",
        classifier_backend=ClassifierBackendKind.SYSTEMONE_MOCK,
        cache_ttl_seconds=600,
        cache_similarity_threshold=0.85,
        cache_fast_accept_threshold=0.95,
        cache_rerank_verify=True,
        cache_rerank_threshold=0.72,
    )
    account_id = uuid4()
    project_id = uuid4()
    attribution = ExecutionAttribution(
        project_id=project_id, actor_type=ActorType.HUMAN, actor_id=uuid4()
    )
    upstream_calls = 0

    async def _upstream() -> SearchResponse:
        nonlocal upstream_calls
        upstream_calls += 1
        await asyncio.sleep(0.04)
        return _sample_search_response("what is reciprocal rank fusion algorithm")

    try:
        # 1) Burst 30 concurrent identical misses under semantic mode -> 1 embed lookup + 1 upstream
        burst_miss = await asyncio.gather(
            *(
                service.execute_search(
                    SearchRequest(query="what is reciprocal rank fusion algorithm", limit=5),
                    policy=policy,
                    account_id=account_id,
                    attribution=attribution,
                    provider_key="tavily",
                    upstream=_upstream,
                )
                for _ in range(30)
            )
        )
        assert len(burst_miss) == 30
        assert upstream_calls == 1, f"Expected 1 upstream call, got {upstream_calls}"
        # Wait deterministically for background indexing of the first entry
        await _drain_background(service)
        pre_paraphrase_embeds = embed_calls

        # 2) Burst 30 identical paraphrases -> coalesced to 1 semantic lookup + 0 upstream
        burst_hits = await asyncio.gather(
            *(
                service.execute_search(
                    SearchRequest(query="describe how reciprocal rank fusion works", limit=5),
                    policy=policy,
                    account_id=account_id,
                    attribution=attribution,
                    provider_key="tavily",
                    upstream=_upstream,
                )
                for _ in range(30)
            )
        )
        assert len(burst_hits) == 30
        assert all(r.cache is not None and r.cache.cached is True for r in burst_hits)
        assert upstream_calls == 1
        assert embed_calls - pre_paraphrase_embeds == 1, (
            f"Expected 1 coalesced embed call for 30 identical paraphrases, "
            f"got {embed_calls - pre_paraphrase_embeds}"
        )

        # 3) Verify batched telemetry flushes cleanly and records all 60 lookups
        await service.flush_touches()
        metrics = await bundle.store.get_metrics(
            project_id=project_id,
            account_id=account_id,
            window_hours=24,
            max_cache_bytes=policy.max_cache_bytes,
            max_entries=policy.max_entries,
            active_backend=policy.backend,
            active_retrieval_mode=policy.retrieval_mode,
            embedding_fingerprint=None,
            now=datetime.now(UTC),
        )
        assert metrics.total_lookups == 60
        assert metrics.total_hits == 59
    finally:
        await service.aclose()
