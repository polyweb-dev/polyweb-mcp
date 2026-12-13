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
