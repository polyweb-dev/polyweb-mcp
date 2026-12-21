"""End-to-end: Polyweb's OpenRouterJevClassifierAdapter against live provider-mock."""

from __future__ import annotations

import pytest
from polyweb.adapters.cache_classifier import OpenRouterJevClassifierAdapter
from polyweb.infrastructure.http import create_async_client
from polyweb.models.cache import CacheVolatilityTier, EffectiveCachePolicy

from tests._support.live_server import LiveMock, polyweb_settings


@pytest.mark.parametrize(
    ("query", "tier", "sub", "cacheable"),
    [
        ("AAPL stock price right now", CacheVolatilityTier.REALTIME, "finance_markets", False),
        ("weather in Berlin right now", CacheVolatilityTier.REALTIME, "weather_events", False),
        ("AWS Lambda pricing this week", CacheVolatilityTier.DYNAMIC, "tech_news_pricing", True),
        ("FastAPI dependency tutorial", CacheVolatilityTier.SEMI_STATIC, "documentation", True),
        ("Pythagorean theorem proof", CacheVolatilityTier.EVERGREEN, "encyclopedic", True),
        (
            "my API key sk-proj-FAKE000000000000",
            CacheVolatilityTier.EVERGREEN,
            "sensitive_or_pii",
            False,
        ),
    ],
)
async def test_openrouter_jev_adapter_interception_tiers_and_pii(
    mock_server: LiveMock, query: str, tier: CacheVolatilityTier, sub: str, cacheable: bool
) -> None:
    """Default https://openrouter.ai routes to provider-mock with zero live spend."""

    client = create_async_client(polyweb_settings(mock_server.origin))
    adapter = OpenRouterJevClassifierAdapter(api_key="or-dev-mock-token", client=client)
    try:
        res = await adapter.classify(query, policy=EffectiveCachePolicy())
        assert (res.category, res.sub_category, res.cacheable) == (tier, sub, cacheable)
        assert res.model == "typesafe/jev-1.14-20261014"
    finally:
        await adapter.aclose()
        await client.aclose()


async def test_openrouter_jev_adapter_direct_local_route_and_health_check(
    mock_server: LiveMock,
) -> None:
    """Direct local /openrouter route and health_check succeed against provider-mock."""

    adapter = OpenRouterJevClassifierAdapter(
        api_key="or-dev-mock-token",
        base_url=f"{mock_server.origin}/openrouter",
        allow_private_endpoints=True,
    )
    try:
        ok, detail = await adapter.health_check()
        assert ok is True and "ready" in detail
    finally:
        await adapter.aclose()


async def test_gemini_decisions_adapter_and_discovery_against_mock(mock_server: LiveMock) -> None:
    """Native Gemini decisions adapter and catalog discovery work end-to-end against mock."""

    import httpx
    from polyweb.adapters.cache_classifier import GeminiDecisionsAdapter
    from polyweb.services.model_discovery import discover_provider_models

    adapter = GeminiDecisionsAdapter(
        api_key="gemini-dev-mock-token",
        base_url=f"{mock_server.origin}/gemini",
        allow_private_endpoints=True,
    )
    try:
        ev = await adapter.classify("Pythagorean theorem proof", policy=EffectiveCachePolicy())
        assert (ev.category, ev.sub_category, ev.cacheable) == (
            CacheVolatilityTier.EVERGREEN,
            "encyclopedic",
            True,
        )
        rt = await adapter.classify("AAPL stock price right now", policy=EffectiveCachePolicy())
        assert (rt.category, rt.sub_category, rt.cacheable) == (
            CacheVolatilityTier.REALTIME,
            "finance_markets",
            False,
        )
        chosen, conf, ver = await adapter.decide_choice(
            "AAPL stock price right now", ["realtime", "evergreen"]
        )
        assert chosen == "realtime" and 0.0 < conf <= 1.0 and ver == "gemini-2.5-flash"
        ok, detail = await adapter.health_check()
        assert ok is True and "ready" in detail
    finally:
        await adapter.aclose()

    disc = await discover_provider_models(
        capability="decisions",
        provider_preset="google_gemini",
        base_url=f"{mock_server.origin}/gemini/v1beta",
        api_key="gemini-dev-mock-token",
        refresh=True,
        allow_private_endpoints=True,
    )
    assert disc.ok is True and "gemini-2.5-flash" in [m.id for m in disc.models]

    # OpenAI-compat /v1beta/openai/* routes also work on the mounted Gemini host.
    async with httpx.AsyncClient(base_url=mock_server.origin) as client:
        hdrs = {"Host": "generativelanguage.googleapis.com", "Authorization": "Bearer gemini-tok"}
        r_m = await client.get("/v1beta/openai/models", headers=hdrs)
        assert r_m.status_code == 200 and any(
            m["id"] == "gemini-2.5-flash" for m in r_m.json()["data"]
        )
        r_e = await client.post(
            "/v1beta/openai/embeddings",
            headers=hdrs,
            json={"model": "text-embedding-004", "input": "hello"},
        )
        assert r_e.status_code == 200 and r_e.json()["data"][0]["embedding"]
        r_c = await client.post(
            "/v1beta/openai/chat/completions",
            headers=hdrs,
            json={"model": "gemini-2.5-flash", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert r_c.status_code == 200 and r_c.json()["choices"][0]["message"]["content"] == "ok"
        assert (
            await client.get("/v1beta/models", headers={"Host": hdrs["Host"]})
        ).status_code == 401
        r_404 = await client.post(
            "/v1beta/models/gemini-2.5-flash:unknown",
            headers={"Host": hdrs["Host"], "x-goog-api-key": "k"},
            json={},
        )
        assert r_404.status_code == 404
        r_bad = await client.post(
            "/v1beta/models/gemini-2.5-flash:generateContent",
            headers={"Host": hdrs["Host"], "x-goog-api-key": "k"},
            content=b"not-json",
        )
        assert r_bad.status_code == 400
        r_emp = await client.post(
            "/v1beta/models/gemini-2.5-flash:generateContent",
            headers={"Host": hdrs["Host"], "x-goog-api-key": "k"},
            json={},
        )
        assert r_emp.status_code == 400
