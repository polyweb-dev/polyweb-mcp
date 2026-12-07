"""Regression coverage: Keenable access tier vs applied search mode (POLYWEBMCP-79).

Keyless ``/v1/search/public`` is the free public tier and does not support the
paid ``pro``/``realtime`` modes. A requested mode on that tier must never be
sent upstream or reported back as if it ran; keyed calls must still forward and
report the requested mode.
"""

import json
from decimal import Decimal

import httpx
import pytest
from pydantic import SecretStr

from polyweb.adapters.keenable import KeenableAdapter
from polyweb.models.contracts import FetchRequest, SearchRequest, UnitKind
from polyweb.services.usage_cost import usage_cost

_PROJECT = "00000000-0000-4000-8000-0000000000aa"
_ITEM = {"title": "Example", "url": "https://example.com/result", "snippet": "A snippet."}


def _adapter(
    requests: list[httpx.Request],
    *,
    api_key: SecretStr | None = None,
    echo_mode: bool = True,
) -> KeenableAdapter:
    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.startswith("/v1/fetch"):
            return httpx.Response(200, json={"content": "body", "request_id": "fetch-1"})
        body = json.loads(request.content)
        payload: dict[str, object] = {"results": [_ITEM], "request_id": "search-1"}
        if echo_mode and "mode" in body:
            # Keenable echoes the mode it received; a keyless echo of a paid
            # mode must not leak into the response as if it had been applied.
            payload["mode"] = body["mode"]
        if api_key is not None:
            payload["usage"] = {"credits": 2, "sku": f"search.{body.get('mode', 'std')}"}
        return httpx.Response(200, json=payload)

    return KeenableAdapter(
        httpx.AsyncClient(transport=httpx.MockTransport(handler)), api_key=api_key
    )


def _search(mode: str | None = None) -> SearchRequest:
    options = {"keenable": {"mode": mode}} if mode is not None else None
    return SearchRequest(project_id=_PROJECT, query="modes", provider_options=options)


@pytest.mark.asyncio
async def test_keyless_default_search_is_public_zero_cost_without_warnings() -> None:
    requests: list[httpx.Request] = []

    response = await _adapter(requests).search(_search())

    assert requests[0].url.path == "/v1/search/public"
    assert "mode" not in json.loads(requests[0].content)
    metadata = response.provider_metadata or {}
    assert metadata["access_tier"] == "keyless"
    assert metadata["applied_mode"] == "public"
    assert metadata.get("mode") not in {"pro", "realtime"}
    for key in ("requested_mode", "ignored_options", "warnings"):
        assert key not in metadata
    assert response.usage.metadata["mode"] == "keyless"
    assert response.usage.metadata["access_tier"] == "keyless"
    cost = usage_cost(response.usage)
    assert cost is not None and cost.usd == Decimal("0")


@pytest.mark.asyncio
@pytest.mark.parametrize("requested", ["pro", "realtime"])
async def test_keyless_search_flags_ignored_paid_mode(requested: str) -> None:
    requests: list[httpx.Request] = []

    response = await _adapter(requests).search(_search(requested))

    assert requests[0].url.path == "/v1/search/public"
    assert "mode" not in json.loads(requests[0].content)
    metadata = response.provider_metadata or {}
    assert metadata["access_tier"] == "keyless"
    assert metadata["applied_mode"] == "public"
    assert metadata["requested_mode"] == requested
    assert metadata["ignored_options"] == ["mode"]
    assert metadata.get("mode") not in {"pro", "realtime"}
    [warning] = metadata["warnings"]
    assert requested in warning and "keyless" in warning and "public" in warning
    usage = response.usage
    assert usage.unit_kind is UnitKind.REQUEST
    assert usage.metadata["access_tier"] == "keyless"
    assert usage.metadata["mode"] == "keyless"
    cost = usage_cost(usage)
    assert cost is not None and cost.usd == Decimal("0")


@pytest.mark.asyncio
async def test_keyless_upstream_mode_echo_cannot_claim_paid_mode() -> None:
    """Even if the public endpoint echoes a paid mode, the response must not claim it."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"results": [_ITEM], "mode": "pro"})

    adapter = KeenableAdapter(httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    response = await adapter.search(_search("pro"))

    metadata = response.provider_metadata or {}
    assert metadata["mode"] == "public"
    assert metadata["applied_mode"] == "public"
    assert metadata["ignored_options"] == ["mode"]


@pytest.mark.asyncio
@pytest.mark.parametrize("requested", ["pro", "realtime"])
async def test_keyed_search_forwards_and_reports_requested_mode(requested: str) -> None:
    requests: list[httpx.Request] = []

    response = await _adapter(requests, api_key=SecretStr("key")).search(_search(requested))

    assert requests[0].url.path == "/v1/search"
    assert json.loads(requests[0].content)["mode"] == requested
    metadata = response.provider_metadata or {}
    assert metadata["access_tier"] == "keyed"
    assert metadata["applied_mode"] == requested
    assert metadata["requested_mode"] == requested
    assert metadata["mode"] == requested
    for key in ("ignored_options", "warnings"):
        assert key not in metadata
    assert response.usage.metadata["mode"] == "keyed"
    assert response.usage.metadata["access_tier"] == "keyed"
    assert response.usage.unit_kind is UnitKind.CREDIT


@pytest.mark.asyncio
async def test_keyed_search_without_echo_reports_requested_mode_as_applied() -> None:
    requests: list[httpx.Request] = []

    response = await _adapter(requests, api_key=SecretStr("key"), echo_mode=False).search(
        _search("realtime")
    )

    metadata = response.provider_metadata or {}
    assert metadata["applied_mode"] == "realtime"
    assert "mode" not in metadata


@pytest.mark.asyncio
@pytest.mark.parametrize(("api_key", "tier"), [(None, "keyless"), (SecretStr("key"), "keyed")])
async def test_fetch_exposes_access_tier(api_key: SecretStr | None, tier: str) -> None:
    requests: list[httpx.Request] = []

    response = await _adapter(requests, api_key=api_key).fetch(
        FetchRequest(project_id=_PROJECT, url="https://example.com/document")
    )

    assert (response.provider_metadata or {})["access_tier"] == tier
    assert response.usage.metadata["access_tier"] == tier
    assert response.usage.metadata["mode"] == tier
