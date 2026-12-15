"""Unit tests for the OpenRouter SystemOne Serper search-intent classifier."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from polyweb.adapters.search_intent_classifier import (
    DEFAULT_OPENROUTER_BASE_URL,
    DEFAULT_SERPER_INTENT_MODEL,
    SERPER_SEARCH_TYPE_CRITERIA,
    SearchIntentClassifier,
    resolve_intent_endpoint_url,
)
from polyweb.models.provider_options import SerperSearchType

ALL_VERTICALS: tuple[SerperSearchType, ...] = (
    "search",
    "news",
    "images",
    "videos",
    "scholar",
    "patents",
    "shopping",
    "places",
    "maps",
)


def _choice_response(
    choice: str,
    *,
    confidence: float | None = 0.94,
    model: str = "typesafe/jev-1.14-20261014",
    probabilities: dict[str, float] | None = None,
) -> dict[str, Any]:
    answer: dict[str, Any] = {"type": "choice", "choice": choice}
    if probabilities is not None:
        answer["probabilities"] = probabilities
    if confidence is not None:
        answer["confidence"] = confidence
    return {
        "id": "gen-dec-1",
        "model": model,
        "provider": "TypeSafe",
        "answers": {"search_type": answer},
    }


@pytest.mark.parametrize("vertical", ALL_VERTICALS)
async def test_classify_all_nine_serper_verticals_and_wire_contract(
    vertical: SerperSearchType,
) -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json=_choice_response(vertical, confidence=0.92))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        classifier = SearchIntentClassifier(api_key="or-test-key", client=client)
        decision = await classifier.classify(
            query=f"query for {vertical}",
            model=DEFAULT_SERPER_INTENT_MODEL,
            min_confidence=0.70,
            timeout_ms=800,
        )

    assert decision.search_type == vertical
    assert decision.confidence == 0.92
    assert decision.model == "typesafe/jev-1.14-20261014"
    assert decision.latency_ms >= 0.0
    assert decision.fallback_reason is None

    assert len(captured) == 1
    req = captured[0]
    assert req.method == "POST"
    assert str(req.url) == "https://openrouter.ai/api/alpha/decisions"
    assert req.headers["authorization"] == "Bearer or-test-key"
    body = json.loads(req.content)
    assert body["model"] == DEFAULT_SERPER_INTENT_MODEL
    assert body["state"] == {
        "query": f"query for {vertical}",
        "operation": "search",
        "provider": "serper",
    }
    q_spec = body["questions"]["search_type"]
    assert q_spec["type"] == "choice"
    assert set(q_spec["criteria"].keys()) == set(SERPER_SEARCH_TYPE_CRITERIA.keys())


async def test_classify_supports_custom_model_switch() -> None:
    seen_models: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        seen_models.append(payload["model"])
        return httpx.Response(
            200,
            json=_choice_response("scholar", confidence=0.91, model="typesafe/jev-2.0-preview"),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        classifier = SearchIntentClassifier(api_key="or-test-key", client=client)
        decision = await classifier.classify(
            query="attention is all you need arxiv paper",
            model="typesafe/jev-2.0-preview",
            min_confidence=0.70,
            timeout_ms=800,
        )

    assert seen_models == ["typesafe/jev-2.0-preview"]
    assert decision.search_type == "scholar"
    assert decision.model == "typesafe/jev-2.0-preview"
    assert decision.fallback_reason is None


async def test_classify_keyless_local_systemone_omits_auth_and_ignores_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keyless endpoints omit Authorization and never leak OPENROUTER_API_KEY from os.environ."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-env-must-never-leak")
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json=_choice_response("news", confidence=0.95))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        classifier = SearchIntentClassifier(base_url="http://localhost:8080", client=client)
        decision = await classifier.classify(query="breaking news today")

    assert decision.search_type == "news"
    assert decision.confidence == 0.95
    assert decision.fallback_reason is None
    assert len(captured) == 1
    assert str(captured[0].url) == "http://localhost:8080/api/alpha/decisions"
    assert "authorization" not in captured[0].headers


@pytest.mark.parametrize(
    ("raw_base_url", "expected_endpoint"),
    [
        (None, f"{DEFAULT_OPENROUTER_BASE_URL}/api/alpha/decisions"),
        ("https://openrouter.ai", "https://openrouter.ai/api/alpha/decisions"),
        ("https://openrouter.ai/", "https://openrouter.ai/api/alpha/decisions"),
        ("https://openrouter.ai/api", "https://openrouter.ai/api/alpha/decisions"),
        ("https://openrouter.ai/api/alpha/decisions", "https://openrouter.ai/api/alpha/decisions"),
        ("http://localhost:8080", "http://localhost:8080/api/alpha/decisions"),
        ("http://localhost:8080/api", "http://localhost:8080/api/alpha/decisions"),
        ("http://localhost:8080/decisions", "http://localhost:8080/decisions"),
        ("http://localhost:8080/v1/decisions", "http://localhost:8080/v1/decisions"),
    ],
)
def test_resolve_intent_endpoint_url_handles_flexible_suffixes(
    raw_base_url: str | None, expected_endpoint: str
) -> None:
    assert resolve_intent_endpoint_url(raw_base_url, allow_private=True) == expected_endpoint


def test_resolve_intent_endpoint_url_enforces_ssrf_guard() -> None:
    assert resolve_intent_endpoint_url("http://127.0.0.1:8080", allow_private=False) is None
    assert resolve_intent_endpoint_url("http://169.254.169.254", allow_private=True) is None
    assert resolve_intent_endpoint_url("http://user:pass@openrouter.ai", allow_private=True) is None


async def test_classify_per_call_base_url_and_api_key_and_cross_origin_guard() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json=_choice_response("scholar", confidence=0.91))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        classifier = SearchIntentClassifier(
            base_url="https://openrouter.ai", api_key="or-default-key", client=client
        )
        # Per-call override with explicit key -> sends per-call key to per-call URL.
        await classifier.classify(
            query="arxiv paper",
            base_url="http://localhost:9000/decisions",
            api_key="local-key",
        )
        # Per-call override to a different origin without key -> NEVER forwards default key!
        await classifier.classify(
            query="arxiv paper",
            base_url="http://localhost:9000/decisions",
            api_key=None,
        )
        # Same-origin path override -> preserves instance key.
        await classifier.classify(
            query="arxiv paper",
            base_url="https://openrouter.ai/api",
        )

    assert [str(r.url) for r in captured] == [
        "http://localhost:9000/decisions",
        "http://localhost:9000/decisions",
        "https://openrouter.ai/api/alpha/decisions",
    ]
    assert captured[0].headers["authorization"] == "Bearer local-key"
    assert "authorization" not in captured[1].headers
    assert captured[2].headers["authorization"] == "Bearer or-default-key"


async def test_classify_fails_open_on_invalid_api_key() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("network must not be called with invalid api_key")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        classifier = SearchIntentClassifier(client=client)
        decision = await classifier.classify(query="latest news", api_key="bad key\r\ninjected")

    assert decision.search_type == "search"
    assert decision.fallback_reason == "invalid_api_key"


async def test_classify_fails_open_on_timeout() -> None:
    async def slow_handler(_request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.5)
        return httpx.Response(200, json=_choice_response("news"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(slow_handler)) as client:
        classifier = SearchIntentClassifier(api_key="or-test-key", client=client)
        decision = await classifier.classify(query="latest news", timeout_ms=100)

    assert decision.search_type == "search"
    assert decision.confidence == 0.0
    assert decision.fallback_reason == "timeout"


@pytest.mark.parametrize(("status_code", "expected_reason"), [(401, "http_401"), (500, "http_500")])
async def test_classify_fails_open_on_http_error(status_code: int, expected_reason: str) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json={"error": {"message": "fail"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        classifier = SearchIntentClassifier(api_key="or-test-key", client=client)
        decision = await classifier.classify(query="buy laptop")

    assert decision.search_type == "search"
    assert decision.confidence == 0.0
    assert decision.fallback_reason == expected_reason


async def test_classify_fails_open_on_network_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        classifier = SearchIntentClassifier(api_key="or-test-key", client=client)
        decision = await classifier.classify(query="restaurants near me")

    assert decision.search_type == "search"
    assert decision.fallback_reason == "network_error"


async def test_classify_fails_open_on_low_confidence() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_choice_response("shopping", confidence=0.55))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        classifier = SearchIntentClassifier(api_key="or-test-key", client=client)
        decision = await classifier.classify(query="apple", min_confidence=0.70)

    assert decision.search_type == "search"
    assert decision.confidence == 0.55
    assert decision.fallback_reason == "low_confidence"


@pytest.mark.parametrize(
    ("response_body", "expected_reason"),
    [
        (_choice_response("unknown_vertical", confidence=0.99), "invalid_choice"),
        ({"answers": {"search_type": {"type": "noul", "noul": 0.9}}}, "invalid_response"),
        ({"answers": {}}, "invalid_response"),
        ("not-a-dict", "invalid_response"),
    ],
)
async def test_classify_fails_open_on_invalid_response(
    response_body: object, expected_reason: str
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=response_body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        classifier = SearchIntentClassifier(api_key="or-test-key", client=client)
        decision = await classifier.classify(query="test query")

    assert decision.search_type == "search"
    assert decision.fallback_reason == expected_reason


async def test_classify_derives_confidence_from_probabilities_when_omitted() -> None:
    probs = {v: (0.96 if v == "patents" else 0.005) for v in ALL_VERTICALS}

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json=_choice_response("patents", confidence=None, probabilities=probs)
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        classifier = SearchIntentClassifier(api_key="or-test-key", client=client)
        decision = await classifier.classify(query="US10123456B2 patent", min_confidence=0.70)

    assert decision.search_type == "patents"
    assert decision.confidence >= 0.95
    assert decision.fallback_reason is None
