"""Opt-in live integration tests for dynamic model discovery against real provider APIs.

Skipped automatically in offline CI unless ``POLYWEB_RUN_LIVE=1`` and the relevant
provider API key environment variables (``OPENROUTER_API_KEY``, ``GEMINI_API_KEY``)
are explicitly configured.
"""

from __future__ import annotations

import os

import pytest

from polyweb.services.model_discovery import clear_discovery_cache, discover_provider_models

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("POLYWEB_RUN_LIVE") != "1",
        reason="Set POLYWEB_RUN_LIVE=1 to execute live model discovery tests",
    ),
]


async def test_live_openrouter_discovery() -> None:
    api_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not api_key:
        pytest.skip("OPENROUTER_API_KEY is not set")
    clear_discovery_cache()
    emb = await discover_provider_models(
        capability="embedding",
        provider_preset="openrouter",
        api_key=api_key,
        refresh=True,
    )
    assert emb.ok is True and len(emb.models) > 0
    dec = await discover_provider_models(
        capability="decisions",
        provider_preset="openrouter",
        api_key=api_key,
        refresh=True,
    )
    assert dec.ok is True


async def test_live_google_gemini_discovery() -> None:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        pytest.skip("GEMINI_API_KEY is not set")
    clear_discovery_cache()
    emb = await discover_provider_models(
        capability="embedding",
        provider_preset="google_gemini",
        api_key=api_key,
        refresh=True,
    )
    assert emb.ok is True and len(emb.models) > 0
    assert all(not m.id.startswith("models/") for m in emb.models)
