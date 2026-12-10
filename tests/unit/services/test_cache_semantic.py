"""Unit tests for the 4-stage 3-zone SemanticCacheEngine (BM25, dense, hybrid, rerank)."""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from polyweb.adapters.cache_classifier import SystemOneMockClassifier
from polyweb.models.cache import (
    CacheHitTier,
    CachePolicyDecision,
    CacheRetrievalMode,
    CacheVolatilityTier,
    ClassifierBackendKind,
    EffectiveCachePolicy,
    EmbeddingBackendKind,
    ExactCacheEntry,
    RerankBackendKind,
)
from polyweb.models.contracts import SearchRequest, SearchResponse, SearchResult
from polyweb.persistence.cache.factory import open_sqlite_cache_bundle
from polyweb.services.cache_semantic import SemanticCacheEngine, fuse_dense_and_bm25


class _StubEmbedder:
    """Deterministic test embedder mapping known phrases to controlled cosine angles."""

    def __init__(self, vectors: dict[str, list[float]]) -> None:
        self._vectors = vectors
        self.calls = 0

    async def embed_batch(
        self, texts: Sequence[str], *, dimensions: int | None = None
    ) -> list[list[float]]:
        del dimensions
        return [await self.embed_one(t) for t in texts]

    async def embed_one(self, text: str, *, dimensions: int | None = None) -> list[float]:
        self.calls += 1
        vec = list(self._vectors.get(text, [0.0, 0.0, 0.0, 1.0]))
        if dimensions is not None and len(vec) < dimensions:
            vec.extend([0.0] * (dimensions - len(vec)))
        norm = math.sqrt(sum(x * x for x in vec))
        return [x / norm for x in vec] if norm > 0 else vec

    async def probe(
        self, *, configured_dimensions: int | None = None
    ) -> tuple[bool, int | None, str]:
        del configured_dimensions
        return True, 4, "stub"

    async def aclose(self) -> None:
        return None


class _StubReranker:
    def __init__(self, score: float) -> None:
        self.score = score
        self.calls = 0

    async def score_pairs(self, query: str, texts: Sequence[str]) -> list[float]:
        del query
        self.calls += 1
        return [max(0.0, self.score - 0.1 * idx) for idx, _ in enumerate(texts)]

    async def score_equivalence(self, incoming_query: str, cached_query: str) -> float:
        del incoming_query, cached_query
        self.calls += 1
        return self.score

    async def probe(self) -> tuple[bool, str]:
        return True, "stub"

    async def aclose(self) -> None:
        return None


def _sample_response(query: str) -> SearchResponse:
    return SearchResponse(
        query=query,
        provider="exa",
        results=[
            SearchResult(
                title="RRF guide",
                url="https://docs.example.com/rrf",
                snippet="Reciprocal rank fusion combines ranked lists cleanly.",
            ),
            SearchResult(
                title="BM25 guide",
                url="https://docs.example.com/bm25",
                snippet="BM25 ranks lexical term matches.",
            ),
        ],
    )


def _exact_entry(
    *,
    key: str,
    scope: str,
    query: str,
    now: datetime,
    filter_hash: str = "fh-1",
) -> ExactCacheEntry:
    resp = _sample_response(query)
    payload = resp.model_dump_json()
    return ExactCacheEntry(
        cache_key=key,
        scope=scope,
        project_id=uuid4(),
        account_id=uuid4(),
        operation="search",
        provider="exa",
        raw_query=query,
        normalized_query=query.lower(),
        filter_hash=filter_hash,
        shape_hash="sh",
        routing_hash="rh",
        cached_limit=5,
        payload_json=payload,
        payload_bytes=len(payload),
        category=CacheVolatilityTier.SEMI_STATIC,
        created_at=now,
        expires_at=now + timedelta(hours=1),
        last_accessed_at=now,
    )


@pytest.mark.asyncio
async def test_semantic_engine_3zone_fast_accept_gray_zone_stage2_guard_and_hybrid(
    tmp_path: Path,
) -> None:
    bundle = open_sqlite_cache_bundle(tmp_path / "sem.db")
    now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    scope = "account:1"
    embedder = _StubEmbedder(
        {
            "what is reciprocal rank fusion": [1.0, 0.0, 0.0, 0.0],
            # Fast-accept zone (~0.99 cosine)
            "explain reciprocal rank fusion": [0.99, 0.14, 0.0, 0.0],
            # Gray zone (~0.91 cosine)
            "how to merge ranked search lists": [0.91, 0.415, 0.0, 0.0],
            # Stage 2 guard trap: high cosine (~0.99) but version mismatch (3.12 vs 3.13)!
            "python 3.12 release features": [0.0, 0.0, 1.0, 0.0],
            "python 3.13 release features": [0.0, 0.0, 0.995, 0.1],
        }
    )
    reranker = _StubReranker(score=0.94)
    engine = SemanticCacheEngine(
        bundle,
        embedding_override=embedder,
        reranker_override=reranker,
        classifier_override=SystemOneMockClassifier(),
    )
    policy = EffectiveCachePolicy(
        cache_enabled=True,
        cache_semantic_enabled=True,
        retrieval_mode=CacheRetrievalMode.HYBRID,
        embedding_backend=EmbeddingBackendKind.TEI,
        embedding_model="jina-v2-small",
        embedding_dimensions=64,
        rerank_backend=RerankBackendKind.HTTP,
        classifier_backend=ClassifierBackendKind.SYSTEMONE_MOCK,
        cache_similarity_threshold=0.86,
        cache_fast_accept_threshold=0.96,
        cache_rerank_verify=True,
        cache_rerank_threshold=0.90,
        fanout_rerank_enabled=True,
    )
    decision = CachePolicyDecision(
        allow_read=True,
        allow_write=True,
        allow_semantic=True,
        read_scopes=(scope,),
        write_scope=scope,
    )
    try:
        # 1) Index evergreen query + versioned query + realtime query
        e_rrf = _exact_entry(
            key="k-rrf", scope=scope, query="what is reciprocal rank fusion", now=now
        )
        await bundle.exact.put_exact(e_rrf)
        await engine.index_entry(
            entry=e_rrf, policy=policy, response=_sample_response(e_rrf.raw_query)
        )
        # SystemOne mock should have reclassified "what is reciprocal rank fusion" -> EVERGREEN!
        updated = await bundle.exact.get_exact_by_key(cache_key="k-rrf", now=now)
        assert updated is not None and updated.category is CacheVolatilityTier.EVERGREEN

        e_py = _exact_entry(
            key="k-py312", scope=scope, query="python 3.12 release features", now=now
        )
        await bundle.exact.put_exact(e_py)
        await engine.index_entry(
            entry=e_py, policy=policy, response=_sample_response(e_py.raw_query)
        )

        # Realtime stock price query must NOT be indexed in semantic vector store
        e_rt = _exact_entry(key="k-rt", scope=scope, query="AAPL stock price", now=now)
        await bundle.exact.put_exact(e_rt)
        await engine.index_entry(
            entry=e_rt, policy=policy, response=_sample_response(e_rt.raw_query)
        )
        rt_updated = await bundle.exact.get_exact_by_key(cache_key="k-rt", now=now)
        assert rt_updated is not None and rt_updated.category is CacheVolatilityTier.REALTIME

        # 2) Fast-accept hit (>= 0.96) skips reranker completely!
        outcome, infer_ms = await engine.lookup(
            request=SearchRequest(query="explain reciprocal rank fusion", limit=3),
            policy=policy,
            decision=decision,
            filter_hash="fh-1",
            now=now,
        )
        assert outcome is not None
        assert outcome.entry.cache_key == "k-rrf"
        assert outcome.tier in (CacheHitTier.SEMANTIC, CacheHitTier.HYBRID)
        assert reranker.calls == 0  # Fast-accept skipped reranker!
        assert infer_ms >= 0.0

        # 3) Gray-zone hit (0.91) verified by symmetric reranker (score 0.94 >= 0.90) -> HIT!
        gray_hit, _ = await engine.lookup(
            request=SearchRequest(query="how to merge ranked search lists", limit=3),
            policy=policy,
            decision=decision,
            filter_hash="fh-1",
            now=now,
        )
        assert gray_hit is not None
        assert gray_hit.entry.cache_key == "k-rrf"
        assert reranker.calls == 1

        # Gray-zone rejected when reranker says 0.40 < 0.90!
        reranker.score = 0.40
        gray_miss, _ = await engine.lookup(
            request=SearchRequest(query="how to merge ranked search lists", limit=3),
            policy=policy,
            decision=decision,
            filter_hash="fh-1",
            now=now,
        )
        assert gray_miss is None

        # 4) Stage 2 lexical guard blocks Python 3.13 from matching Python 3.12 despite 0.99 cosine!
        version_miss, _ = await engine.lookup(
            request=SearchRequest(query="python 3.13 release features", limit=3),
            policy=policy,
            decision=decision,
            filter_hash="fh-1",
            now=now,
        )
        assert version_miss is None

        # 5) BM25-only mode works without calling embedder!
        embed_before = embedder.calls
        reranker.score = 0.95
        bm25_policy = policy.model_copy(update={"retrieval_mode": CacheRetrievalMode.BM25})
        bm25_hit, _ = await engine.lookup(
            request=SearchRequest(query="reciprocal rank fusion", limit=3),
            policy=bm25_policy,
            decision=decision,
            filter_hash="fh-1",
            now=now,
        )
        assert bm25_hit is not None and bm25_hit.tier is CacheHitTier.BM25
        assert embedder.calls == embed_before

        # 6) Post-RRF fanout snippet reranking
        reranked = await engine.rerank_results(
            "rrf", _sample_response("rrf").results, policy=policy
        )
        assert len(reranked) == 2 and reranked[0].score is not None

        # 7) Delete exact keys removes vector pointers
        assert await engine.delete_exact_keys(["k-rrf"]) >= 1
    finally:
        await engine.aclose()
        await bundle.aclose()


def test_fuse_dense_and_bm25_promotes_consensus_candidates() -> None:
    from polyweb.models.cache import SemanticMatch, SparseMatch

    dense = [
        SemanticMatch(
            entry_id="a",
            exact_key="a",
            scope="s",
            normalized_query="alpha",
            raw_query="alpha",
            score=0.92,
        ),
        SemanticMatch(
            entry_id="b",
            exact_key="b",
            scope="s",
            normalized_query="beta",
            raw_query="beta",
            score=0.90,
        ),
    ]
    sparse = [
        SparseMatch(
            exact_key="b", scope="s", normalized_query="beta", raw_query="beta", bm25_score=-2.0
        )
    ]
    fused = fuse_dense_and_bm25(dense, sparse, limit=5)
    assert fused[0].exact_key == "b"  # Consensus across dense + BM25 wins RRF!
    assert fused[0].from_dense and fused[0].from_bm25
    assert fused[0].dense_score == pytest.approx(0.90)
