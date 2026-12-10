"""Unit tests for cache embedding, reranker, and SystemOne classifier adapters."""

from __future__ import annotations

import json
import math

import httpx
import pytest

from polyweb.adapters.cache_classifier import (
    SystemOneHttpClassifier,
    SystemOneMockClassifier,
    build_query_classifier,
    classify_systemone_mock,
)
from polyweb.adapters.cache_embedding import (
    FastEmbedAdapter,
    HttpEmbeddingAdapter,
    build_embedding_provider,
    l2_normalize,
    slice_and_normalize,
)
from polyweb.adapters.cache_reranker import HttpRerankerAdapter, build_reranker_provider
from polyweb.models.cache import (
    CacheVolatilityTier,
    ClassifierBackendKind,
    EffectiveCachePolicy,
    EmbeddingBackendKind,
    RerankBackendKind,
    RerankProtocolKind,
)


def test_l2_normalize_and_mrl_slicing() -> None:
    unit = l2_normalize([3.0, 4.0])
    assert unit == pytest.approx([0.6, 0.8])
    assert l2_normalize([0.0, 0.0]) == [0.0, 0.0]

    sliced = slice_and_normalize([3.0, 4.0, 100.0, 200.0], dimensions=2)
    assert len(sliced) == 2
    assert math.isclose(sum(v * v for v in sliced), 1.0, rel_tol=1e-6)
    assert sliced == pytest.approx([0.6, 0.8])


@pytest.mark.asyncio
async def test_http_embedding_adapter_openai_tei_and_probe() -> None:
    seen_paths: list[str] = []
    seen_auth: list[str | None] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_paths.append(req.url.path)
        seen_auth.append(req.headers.get("Authorization"))
        if req.url.path == "/v1/embeddings":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"index": 1, "embedding": [0.0, 3.0, 4.0, 0.0]},
                        {"index": 0, "embedding": [3.0, 4.0, 0.0, 0.0]},
                    ]
                },
            )
        if req.url.path == "/embed":
            return httpx.Response(200, json=[[1.0, 2.0, 2.0, 0.0]])
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        oai = HttpEmbeddingAdapter(
            backend=EmbeddingBackendKind.OPENAI_COMPAT,
            base_url="http://embed.local",
            model="jina-v2-small",
            api_key="secret-embed",
            client=client,
        )
        vecs = await oai.embed_batch(["first", "second"], dimensions=2)
        assert len(vecs) == 2
        assert vecs[0] == pytest.approx([0.6, 0.8])
        assert seen_auth[-1] == "Bearer secret-embed"

        ok_match, detected, detail = await oai.probe(configured_dimensions=4)
        assert ok_match is True and detected == 4 and "4d" in detail

        ok_mrl, detected_mrl, detail_mrl = await oai.probe(configured_dimensions=2)
        assert ok_mrl is True and detected_mrl == 4 and "MRL" in detail_mrl

        ok_too_big, detected_big, _ = await oai.probe(configured_dimensions=8)
        assert ok_too_big is False and detected_big == 4

        tei = HttpEmbeddingAdapter(
            backend=EmbeddingBackendKind.TEI,
            base_url="http://embed.local",
            client=client,
        )
        v = await tei.embed_one("hello", dimensions=4)
        assert len(v) == 4
        assert "/embed" in seen_paths

    assert (
        build_embedding_provider(backend=EmbeddingBackendKind.NONE, base_url=None, model=None)
        is None
    )
    assert isinstance(
        build_embedding_provider(backend=EmbeddingBackendKind.FASTEMBED, base_url=None, model=None),
        FastEmbedAdapter,
    )


@pytest.mark.asyncio
async def test_http_reranker_adapter_tei_cohere_openai_and_symmetric_equivalence() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        if req.url.path == "/rerank":
            # Deliberately asymmetric: q1 -> q2 = 0.95, q2 -> q1 = 0.72.
            q = body["query"]
            if q.startswith("short"):
                return httpx.Response(200, json=[{"index": 0, "score": 0.95}])
            if len(body["texts"]) == 2:
                return httpx.Response(
                    200, json=[{"index": 0, "score": 0.98}, {"index": 1, "score": 0.05}]
                )
            return httpx.Response(200, json=[{"index": 0, "score": 0.72}])
        if req.url.path == "/v2/rerank":
            return httpx.Response(200, json={"results": [{"index": 0, "relevance_score": 0.88}]})
        if req.url.path == "/v1/chat/completions":
            return httpx.Response(200, json={"choices": [{"message": {"content": "YES"}}]})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        tei = HttpRerankerAdapter(
            protocol=RerankProtocolKind.TEI,
            base_url="http://rerank.local",
            api_key="rk",
            client=client,
        )
        # Symmetric min(0.95, 0.72) == 0.72!
        assert await tei.score_equivalence("short query", "longer specific query") == pytest.approx(
            0.72
        )
        ok, detail = await tei.probe()
        assert ok is True and "tei" in detail

        cohere = HttpRerankerAdapter(
            protocol=RerankProtocolKind.COHERE_V2,
            base_url="http://rerank.local",
            model="rerank-v3.5",
            client=client,
        )
        assert await cohere.score_pairs("q", ["doc"]) == pytest.approx([0.88])

        judge = HttpRerankerAdapter(
            protocol=RerankProtocolKind.OPENAI_COMPAT,
            base_url="http://rerank.local",
            model="gpt-4o-mini",
            client=client,
        )
        assert await judge.score_pairs("q1", ["q2"]) == [1.0]

    assert (
        build_reranker_provider(
            backend=RerankBackendKind.NONE,
            protocol=RerankProtocolKind.TEI,
            base_url="http://x",
            model=None,
        )
        is None
    )


@pytest.mark.asyncio
async def test_systemone_mock_and_http_classifiers() -> None:
    policy = EffectiveCachePolicy()
    market = classify_systemone_mock("AAPL stock price", policy=policy)
    assert market.category is CacheVolatilityTier.REALTIME
    assert market.sub_category == "market_quotes"

    weather = classify_systemone_mock("weather in Berlin today", policy=policy)
    assert weather.category is CacheVolatilityTier.REALTIME
    assert weather.sub_category == "weather_live"

    rel = classify_systemone_mock("Python 3.13 release notes", policy=policy)
    assert rel.category is CacheVolatilityTier.DYNAMIC
    assert rel.sub_category == "software_releases"

    algo = classify_systemone_mock("what is reciprocal rank fusion", policy=policy)
    assert algo.category is CacheVolatilityTier.EVERGREEN
    assert algo.sub_category == "reference_and_algorithms"

    docs = classify_systemone_mock("configure sqlite wal mode", policy=policy)
    assert docs.category is CacheVolatilityTier.SEMI_STATIC

    mock_clf = SystemOneMockClassifier()
    ok_mock, detail_mock = await mock_clf.probe()
    assert ok_mock is True and "evergreen" in detail_mock

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/classify"
        return httpx.Response(
            200,
            json={
                "category": "realtime",
                "sub_category": "live_sports",
                "recommended_ttl_seconds": 9999,
                "confidence": 0.93,
                "reason": "Live sports event",
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        http_clf = SystemOneHttpClassifier(
            base_url="http://systemone.local",
            model="sys1-v1",
            api_key="sys-key",
            client=client,
        )
        res = await http_clf.classify("nba score", policy=policy)
        assert res.category is CacheVolatilityTier.REALTIME
        assert res.recommended_ttl_seconds <= 120  # Realtime cap enforced!
        assert res.source is ClassifierBackendKind.SYSTEMONE_HTTP
        ok_http, _ = await http_clf.probe()
        assert ok_http is True

    assert build_query_classifier(backend=ClassifierBackendKind.HEURISTIC) is None
    assert isinstance(
        build_query_classifier(backend=ClassifierBackendKind.SYSTEMONE_MOCK),
        SystemOneMockClassifier,
    )
