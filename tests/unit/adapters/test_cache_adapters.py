"""Unit tests for cache embedding, reranker, and SystemOne classifier adapters."""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime, timedelta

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
    effective_embedding_model,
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
    validate_cache_endpoint_url,
)


def test_l2_normalize_mrl_slicing_and_non_finite_rejection() -> None:
    unit = l2_normalize([3.0, 4.0])
    assert unit == pytest.approx([0.6, 0.8])
    assert l2_normalize([0.0, 0.0]) == [0.0, 0.0]

    sliced = slice_and_normalize([3.0, 4.0, 100.0, 200.0], dimensions=2)
    assert len(sliced) == 2
    assert math.isclose(sum(v * v for v in sliced), 1.0, rel_tol=1e-6)
    assert sliced == pytest.approx([0.6, 0.8])

    with pytest.raises(ValueError, match="non-finite"):
        l2_normalize([1.0, float("nan")])
    with pytest.raises(ValueError, match="non-finite"):
        l2_normalize([float("inf"), 0.0])
    with pytest.raises(ValueError, match="fewer than configured"):
        slice_and_normalize([1.0, 2.0], dimensions=4)

    assert effective_embedding_model(EmbeddingBackendKind.TEI, None) == "default"
    assert effective_embedding_model(EmbeddingBackendKind.TEI, "  ") == "default"
    assert effective_embedding_model(EmbeddingBackendKind.TEI, "bge-small") == "bge-small"
    assert effective_embedding_model(EmbeddingBackendKind.OPENAI_COMPAT, None) is None


@pytest.mark.asyncio
async def test_http_embedding_adapter_openai_tei_url_normalization_and_validation() -> None:
    seen_paths: list[str] = []
    seen_auth: list[str | None] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_paths.append(req.url.path)
        seen_auth.append(req.headers.get("Authorization"))
        body = json.loads(req.content)
        if req.url.path == "/v1/embeddings":
            if body.get("input") == ["nan-query"]:
                return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0, 0.0]}]})
            if body.get("input") == ["short-count"]:
                return httpx.Response(200, json={"data": []})
            return httpx.Response(
                200,
                json={"data": [{"index": 0, "embedding": [3.0, 4.0, 0.0, 0.0]}]},
            )
        if req.url.path == "/embed":
            return httpx.Response(200, json=[[1.0, 2.0, 2.0, 0.0]])
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        # Base URL ending in /v1 must NOT double to /v1/v1/embeddings.
        oai_v1 = HttpEmbeddingAdapter(
            backend=EmbeddingBackendKind.OPENAI_COMPAT,
            base_url="http://embed.local/v1",
            model="jina-v2-small",
            api_key="secret-embed",
            client=client,
        )
        vec = await oai_v1.embed_one("first", dimensions=2)
        assert vec == pytest.approx([0.6, 0.8])
        assert seen_paths[-1] == "/v1/embeddings"
        assert seen_auth[-1] == "Bearer secret-embed"

        with pytest.raises(ValueError, match="returned 0 vectors"):
            await oai_v1.embed_one("short-count", dimensions=2)

        ok_match, detected, detail = await oai_v1.probe(configured_dimensions=4)
        assert ok_match is True and detected == 4 and "4d" in detail

        ok_mrl, detected_mrl, detail_mrl = await oai_v1.probe(configured_dimensions=2)
        assert ok_mrl is True and detected_mrl == 4 and "MRL" in detail_mrl

        ok_too_big, detected_big, _ = await oai_v1.probe(configured_dimensions=8)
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
async def test_http_reranker_adapter_tei_cohere_v2_url_join_nan_and_symmetric() -> None:
    seen_paths: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_paths.append(req.url.path)
        body = json.loads(req.content)
        if req.url.path == "/rerank":
            q = body["query"]
            if q == "nan-check":
                # Simulate raw non-finite float string parsed as NaN in JSON extensions or extreme
                return httpx.Response(200, content=b'[{"index": 0, "score": NaN}]')
            if q.startswith("short"):
                return httpx.Response(200, json=[{"index": 0, "score": 0.95}])
            if len(body["texts"]) == 2:
                return httpx.Response(
                    200, json=[{"index": 0, "score": 0.98}, {"index": 1, "score": 0.05}]
                )
            return httpx.Response(200, json=[{"index": 0, "score": 0.72}])
        if req.url.path == "/v2/rerank":
            return httpx.Response(200, json={"results": [{"index": 0, "relevance_score": 0.88}]})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        tei = HttpRerankerAdapter(
            backend=RerankBackendKind.TEI,
            base_url="http://rerank.local",
            api_key="rk",
            client=client,
        )
        assert await tei.score_equivalence("short query", "longer specific query") == pytest.approx(
            0.72
        )
        assert await tei.score_pairs("nan-check", ["doc"]) == [0.0]
        ok, detail = await tei.probe()
        assert ok is True and "tei" in detail

        # Base URL ending in /v2 must NOT double to /v2/v2/rerank.
        cohere = HttpRerankerAdapter(
            backend=RerankBackendKind.COHERE_V2,
            base_url="http://rerank.local/v2",
            model="rerank-v3.5",
            client=client,
        )
        assert await cohere.score_pairs("q", ["doc"]) == pytest.approx([0.88])
        assert seen_paths[-1] == "/v2/rerank"

    assert (
        build_reranker_provider(
            backend=RerankBackendKind.NONE,
            base_url="http://x",
            model=None,
        )
        is None
    )


@pytest.mark.asyncio
async def test_systemone_mock_and_http_classifiers_clamping_and_fail_closed() -> None:
    policy = EffectiveCachePolicy()
    now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)

    assert (
        classify_systemone_mock("AAPL stock price", policy=policy).category
        is CacheVolatilityTier.REALTIME
    )
    # Bare weather query (without "today") must still be REALTIME.
    assert (
        classify_systemone_mock("what is the weather in paris", policy=policy).category
        is CacheVolatilityTier.REALTIME
    )
    assert (
        classify_systemone_mock("Python 3.13 release notes", policy=policy).category
        is CacheVolatilityTier.DYNAMIC
    )
    assert (
        classify_systemone_mock("what is reciprocal rank fusion", policy=policy).category
        is CacheVolatilityTier.EVERGREEN
    )
    assert (
        classify_systemone_mock("configure sqlite wal mode", policy=policy).category
        is CacheVolatilityTier.SEMI_STATIC
    )
    # Dynamic result signals (recent published dates / news domains) clamp evergreen to DYNAMIC.
    news_clamped = classify_systemone_mock(
        "what is the new policy change",
        policy=policy,
        published_dates=(now - timedelta(hours=2), now - timedelta(hours=5)),
        result_domains=("reuters.com", "bbc.com"),
        now=now,
    )
    assert news_clamped.category is CacheVolatilityTier.DYNAMIC

    mock_clf = SystemOneMockClassifier()
    ok_mock, detail_mock = await mock_clf.probe()
    assert ok_mock is True and "evergreen" in detail_mock

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/classify"
        body = json.loads(req.content)
        if body["query"] == "unknown-cat":
            return httpx.Response(200, json={"category": "made_up_tier", "confidence": 0.9})
        if body["query"] == "not-cacheable":
            return httpx.Response(
                200,
                json={"category": "evergreen", "recommended_ttl_seconds": 3600, "cacheable": False},
            )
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
        assert res.recommended_ttl_seconds <= 120
        assert res.source is ClassifierBackendKind.SYSTEMONE_HTTP

        unknown = await http_clf.classify("unknown-cat", policy=policy)
        assert unknown.category is CacheVolatilityTier.DYNAMIC

        uncacheable = await http_clf.classify("not-cacheable", policy=policy)
        assert uncacheable.cacheable is False
        assert uncacheable.recommended_ttl_seconds == 0

        ok_http, _ = await http_clf.probe()
        assert ok_http is True

    assert build_query_classifier(backend=ClassifierBackendKind.HEURISTIC) is None
    assert (
        build_query_classifier(backend=ClassifierBackendKind.SYSTEMONE_HTTP, base_url=None) is None
    )
    assert isinstance(
        build_query_classifier(backend=ClassifierBackendKind.SYSTEMONE_MOCK),
        SystemOneMockClassifier,
    )


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://2852039166/latest/meta-data",
        "http://0xa9fea9fe/latest/meta-data",
        "http://169.254.43518/latest/meta-data",
        "http://[::ffff:169.254.169.254]/latest/meta-data",
        "http://0/status",
        "http://qdrant:99999",
        "http://qdrant:6333?token=abc",
        "http://qdrant:6333#section",
    ],
)
def test_validate_cache_endpoint_url_rejects_alternate_ipv4_ssrf_port_query_and_fragment(
    bad_url: str,
) -> None:
    with pytest.raises(ValueError):
        validate_cache_endpoint_url(bad_url)


def test_validate_cache_endpoint_url_allows_valid_local_and_remote_endpoints() -> None:
    assert validate_cache_endpoint_url("http://127.0.0.1:6333") == "http://127.0.0.1:6333"
    assert validate_cache_endpoint_url("http://[::1]:8081") == "http://[::1]:8081"
    assert validate_cache_endpoint_url("http://qdrant:6333") == "http://qdrant:6333"
    assert validate_cache_endpoint_url("https://api.openai.com/v1") == "https://api.openai.com/v1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw_body",
    [
        b"[]",
        b"null",
        b'{"category": "evergreen", "confidence": null}',
        b'{"category": "evergreen", "confidence": true}',
        b'{"category": "evergreen", "confidence": NaN}',
        b'{"category": "evergreen", "recommended_ttl_seconds": true}',
        b'{"category": "evergreen", "recommended_ttl_seconds": Infinity}',
        b'{"category": "evergreen", "recommended_ttl_seconds": "bad"}',
    ],
)
async def test_systemone_http_classifier_rejects_malformed_json_with_value_error(
    raw_body: bytes,
) -> None:
    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=raw_body, headers={"Content-Type": "application/json"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        clf = SystemOneHttpClassifier(base_url="http://systemone.local", client=client)
        with pytest.raises(ValueError):
            await clf.classify("test query", policy=EffectiveCachePolicy())
