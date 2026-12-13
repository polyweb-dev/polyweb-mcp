"""Unit tests for SerperAdapter: search verticals, URL scrape, retries, and credit settlement."""

from __future__ import annotations

import json
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from polyweb.adapters.registry import adapter_factory
from polyweb.adapters.serper import SerperAdapter
from polyweb.configuration.provider_limits import (
    CATALOG_RECORD_COUNT,
    PROVIDER_IDS,
    provider_limit_defaults,
    provider_tier_defaults,
)
from polyweb.infrastructure.resilience import (
    ProviderOperationError,
    ResilientRunner,
    install_dispatch_observer,
    reset_dispatch_observer,
)
from polyweb.models.contracts import (
    FetchRequest,
    SearchRequest,
    UnitKind,
    UsageOperation,
)
from polyweb.models.provider_limits import AuthMode, BudgetModel, LimitOperation, RateWindowName
from polyweb.models.provider_names import ProviderName
from polyweb.models.provider_options import (
    FetchProviderOptions,
    SearchProviderOptions,
    SerperFetchOptions,
    SerperSearchOptions,
    SerperSearchType,
)
from polyweb.services.monitoring import _terminal_quota_402
from polyweb.services.pool_budget import actual_price, failure_price, request_price

_KEY = SecretStr("serper-test-key-0123456789")


def _build_adapter(
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    max_attempts: int = 3,
) -> tuple[httpx.AsyncClient, SerperAdapter]:
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        headers={"User-Agent": "polyweb-test/1.0"},
    )

    async def _no_sleep(_delay: float) -> None:
        return None

    runner = ResilientRunner(client, max_attempts=max_attempts, base_delay=0.0, sleeper=_no_sleep)
    return client, SerperAdapter(client, runner=runner, api_key=_KEY)


def test_serper_adapter_registration_capabilities_and_fail_closed_init() -> None:
    assert adapter_factory("serper") is SerperAdapter
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200)))
    for bad_key in (None, SecretStr(""), SecretStr("   ")):
        with pytest.raises(ProviderOperationError) as exc_info:
            SerperAdapter(client, api_key=bad_key)
        assert exc_info.value.error.code == "configuration_error"
        assert exc_info.value.error.retryable is False

    adapter = SerperAdapter(client, api_key=_KEY)
    assert adapter.name == ProviderName.SERPER
    assert adapter.capabilities.search is True
    assert adapter.capabilities.fetch is True
    assert adapter.capabilities.quota is False
    assert adapter.dispatch_runner is adapter._runner


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("search_type", "payload", "expected_url", "expected_credits"),
    [
        (
            "search",
            {
                "organic": [{"title": "Web", "link": "https://example.com/w", "snippet": "s"}],
                "credits": 1,
            },
            "https://example.com/w",
            1,
        ),
        (
            "news",
            {
                "news": [{"title": "News", "link": "https://example.com/n", "snippet": "s"}],
                "credits": 1,
            },
            "https://example.com/n",
            1,
        ),
        (
            "images",
            {"images": [{"title": "Img", "imageUrl": "https://example.com/i.png"}], "credits": 1},
            "https://example.com/i.png",
            1,
        ),
        (
            "videos",
            {
                "videos": [{"title": "Vid", "link": "https://example.com/v", "duration": "2:00"}],
                "credits": 1,
            },
            "https://example.com/v",
            1,
        ),
        (
            "scholar",
            {
                "organic": [{"title": "Paper", "link": "https://arxiv.org/abs/1", "year": 2024}],
                "credits": 1,
            },
            "https://arxiv.org/abs/1",
            1,
        ),
        (
            "patents",
            {"organic": [{"title": "Pat", "link": "https://patents.google.com/p/1"}], "credits": 1},
            "https://patents.google.com/p/1",
            1,
        ),
        (
            "shopping",
            {
                "shopping": [
                    {"title": "Item", "link": "https://shop.example.com/1", "price": "$9"}
                ],
                "credits": 2,
            },
            "https://shop.example.com/1",
            2,
        ),
        (
            "places",
            {"places": [{"title": "Cafe", "website": "https://cafe.example.com"}], "credits": 1},
            "https://cafe.example.com/",
            1,
        ),
        (
            "maps",
            {"places": [{"title": "Park", "placeId": "ChIJ123"}], "credits": 3},
            "https://www.google.com/maps/place/?q=place_id:ChIJ123",
            3,
        ),
    ],
)
async def test_serper_search_all_nine_verticals_and_wire_contract(
    search_type: SerperSearchType,
    payload: dict[str, Any],
    expected_url: str,
    expected_credits: int,
) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=payload)

    client, adapter = _build_adapter(handler)
    async with client:
        req = SearchRequest(
            query="coffee",
            limit=5,
            provider_options=SearchProviderOptions(
                serper=SerperSearchOptions(search_type=search_type, gl="us", hl="en")
            ),
        )
        response = await adapter.search(req)

    assert len(seen) == 1
    wire = seen[0]
    assert wire.method == "POST"
    assert str(wire.url) == f"https://google.serper.dev/{search_type}"
    assert wire.headers["x-api-key"] == _KEY.get_secret_value()
    assert wire.headers["content-type"] == "application/json"
    assert json.loads(wire.content) == {"q": "coffee", "num": 5, "gl": "us", "hl": "en"}

    assert response.provider == "serper"
    assert len(response.results) == 1
    assert str(response.results[0].url) == expected_url
    assert response.provider_metadata == {"search_type": search_type}
    assert response.usage is not None
    assert response.usage.units == Decimal(expected_credits)
    assert response.usage.unit_kind is UnitKind.CREDIT


@pytest.mark.asyncio
async def test_serper_fetch_url_only_truncation_and_pool_settlement() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "markdown": "# Title\n\nBody text here",
                "metadata": {"title": "Page Title"},
                "links": ["https://example.com/a"],
                "credits": 2,
            },
        )

    client, adapter = _build_adapter(handler)
    async with client:
        req = FetchRequest(
            url="https://example.com/article",
            max_chars=10,
            provider_options=FetchProviderOptions(
                serper=SerperFetchOptions(include_markdown=True, include_links=True)
            ),
        )
        response = await adapter.fetch(req)

    assert len(seen) == 1
    assert seen[0].method == "POST"
    assert str(seen[0].url) == "https://scrape.serper.dev"
    assert seen[0].headers["x-api-key"] == _KEY.get_secret_value()
    assert json.loads(seen[0].content) == {
        "url": "https://example.com/article",
        "includeMarkdown": True,
        "includeLinks": True,
    }
    assert response.provider == "serper"
    assert response.document.title == "Page Title"
    assert response.document.content == "# Title\n\nB"
    assert response.document.metadata["truncated"] is True
    assert response.document.content_type == "text/markdown"
    assert response.usage is not None
    assert response.usage.units == Decimal("2")
    assert response.usage.unit_kind is UnitKind.CREDIT

    # Pre-dispatch reserves 10 credits ($0.010), post-call settles to reported 2 credits ($0.002).
    fetch_record = next(
        r
        for r in provider_limit_defaults()
        if r.provider == "serper" and r.operation is LimitOperation.FETCH
    )
    assert request_price(fetch_record, req) == Decimal("0.010")
    assert actual_price(fetch_record, response) == Decimal("0.002")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "expected_code", "expected_retryable", "expected_calls", "is_terminal_402"),
    [
        (401, "invalid_api_key", False, 1, False),
        (403, "invalid_api_key", False, 1, False),
        (402, "quota_exhausted", False, 1, True),
        (429, "rate_limited", True, 3, False),
        (500, "http_error", True, 3, False),
        (503, "http_error", True, 3, False),
    ],
)
async def test_serper_http_error_mapping_retries_and_zero_billed_on_5xx(
    status: int,
    expected_code: str,
    expected_retryable: bool,
    expected_calls: int,
    is_terminal_402: bool,
) -> None:
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(status, json={"message": "error"})

    client, adapter = _build_adapter(handler, max_attempts=3)
    async with client:
        with pytest.raises(ProviderOperationError) as exc_info:
            await adapter.search(SearchRequest(query="test", limit=5))

    err = exc_info.value.error
    assert calls == expected_calls
    assert err.provider == "serper"
    assert err.code == expected_code
    assert err.retryable is expected_retryable
    assert err.status_code == status
    assert _terminal_quota_402(exc_info.value) is is_terminal_402

    search_record = next(
        r
        for r in provider_limit_defaults()
        if r.provider == "serper" and r.operation is LimitOperation.SEARCH
    )
    assert failure_price(search_record, err) is None
    assert "charged_document" not in err.details
    assert "native_credits" not in err.details


@pytest.mark.asyncio
async def test_serper_estimate_cost_malformed_responses_and_limit_catalog() -> None:
    client, adapter = _build_adapter(lambda _r: httpx.Response(200, json={"unexpected": True}))
    async with client:
        est_std = await adapter.estimate_cost(SearchRequest(query="q", limit=10))
        est_maps = await adapter.estimate_cost(
            SearchRequest(
                query="q",
                limit=5,
                provider_options=SearchProviderOptions(
                    serper=SerperSearchOptions(search_type="maps")
                ),
            )
        )
        est_fetch = await adapter.estimate_cost(FetchRequest(url="https://example.com"))
        assert (est_std.operation, est_std.units) == (UsageOperation.SEARCH, Decimal("1"))
        assert (est_maps.operation, est_maps.units) == (UsageOperation.SEARCH, Decimal("3"))
        assert (est_fetch.operation, est_fetch.units) == (UsageOperation.FETCH, Decimal("10"))

        with pytest.raises(ProviderOperationError) as fetch_err:
            await adapter.fetch(FetchRequest(url="https://example.com"))
        assert fetch_err.value.error.code == "invalid_response"

    records = provider_limit_defaults()
    assert len(records) == CATALOG_RECORD_COUNT == 26
    assert "serper" in PROVIDER_IDS
    serper_records = [r for r in records if r.provider == "serper"]
    assert len(serper_records) == 2
    for record in serper_records:
        assert record.auth_mode is AuthMode.KEYED
        assert record.native_unit is UnitKind.CREDIT
        assert record.native_pool_id == "serper:keyed:credit"
        assert record.budget is not None and record.budget.model is BudgetModel.CREDITS
        assert record.conversion_profile.native_usd_per_unit == Decimal("0.001")
        assert record.rate is not None and len(record.rate.windows) == 1
        assert record.rate.windows[0].limit == Decimal("50")
        assert record.rate.windows[0].window is RateWindowName.SECOND
    assert "serper:keyed" in provider_tier_defaults()


class _RecordingObserver:
    def __init__(self) -> None:
        self.events: list[tuple[object | None, BaseException | None, bool]] = []

    async def begin(self) -> object:
        return len(self.events)

    async def end(
        self,
        _token: object,
        *,
        result: object | None = None,
        error: BaseException | None = None,
        retryable: bool = False,
    ) -> None:
        self.events.append((result, error, retryable))


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["search", "fetch"])
@pytest.mark.parametrize(
    ("status", "expected_code", "body"),
    [
        (401, "invalid_api_key", "Unauthorized"),
        (402, "quota_exhausted", "Payment Required"),
        (403, "invalid_api_key", "<html>Forbidden</html>"),
        (501, "http_error", "Not Implemented"),
    ],
)
async def test_serper_non_retryable_errors_report_error_to_dispatch_observer(
    operation: str, status: int, expected_code: str, body: str
) -> None:
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(status, text=body, headers={"content-type": "text/plain"})

    observer = _RecordingObserver()
    client, adapter = _build_adapter(handler, max_attempts=3)
    token = install_dispatch_observer(observer)
    try:
        async with client:
            with pytest.raises(ProviderOperationError) as exc_info:
                if operation == "search":
                    await adapter.search(SearchRequest(query="test", limit=5))
                else:
                    await adapter.fetch(FetchRequest(url="https://example.com/page"))
    finally:
        reset_dispatch_observer(token)

    err = exc_info.value.error
    assert calls == 1
    assert (err.code, err.retryable, err.status_code) == (expected_code, False, status)
    assert len(observer.events) == 1
    result, observed_error, retryable = observer.events[0]
    assert result is None
    assert observed_error is exc_info.value
    assert retryable is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "expected_code"),
    [(429, "rate_limited"), (500, "http_error"), (503, "http_error")],
)
async def test_serper_fetch_retryable_http_errors_and_non_json_body(
    status: int, expected_code: str
) -> None:
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(status, text="<html>upstream error</html>")

    observer = _RecordingObserver()
    client, adapter = _build_adapter(handler, max_attempts=3)
    token = install_dispatch_observer(observer)
    try:
        async with client:
            with pytest.raises(ProviderOperationError) as exc_info:
                await adapter.fetch(FetchRequest(url="https://example.com/page"))
    finally:
        reset_dispatch_observer(token)

    assert calls == 3
    assert exc_info.value.error.code == expected_code
    assert exc_info.value.error.retryable is True
    assert len(observer.events) == 3
    assert all(retryable is True and err is None for _, err, retryable in observer.events)


@pytest.mark.asyncio
async def test_serper_options_none_text_plain_and_non_json_200() -> None:
    seen: list[httpx.Request] = []
    responses = iter(
        [
            httpx.Response(
                200,
                json={
                    "organic": [{"title": "Web", "link": "https://example.com/w", "snippet": "s"}],
                    "credits": 1,
                },
            ),
            httpx.Response(
                200,
                json={"text": "Plain text only", "metadata": {"title": "Plain"}, "credits": 1},
            ),
            httpx.Response(200, text="<html>not json</html>"),
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return next(responses)

    client, adapter = _build_adapter(handler)
    async with client:
        s_resp = await adapter.search(SearchRequest(query="plain", limit=5))
        f_resp = await adapter.fetch(FetchRequest(url="https://example.com/plain"))
        with pytest.raises(ProviderOperationError) as bad_json:
            await adapter.fetch(FetchRequest(url="https://example.com/broken"))

    assert str(seen[0].url) == "https://google.serper.dev/search"
    assert json.loads(seen[0].content) == {"q": "plain", "num": 5}
    assert s_resp.provider == "serper" and len(s_resp.results) == 1
    assert json.loads(seen[1].content) == {
        "url": "https://example.com/plain",
        "includeMarkdown": True,
    }
    assert f_resp.document.content == "Plain text only"
    assert f_resp.document.content_type == "text/plain"
    assert f_resp.document.title == "Plain"
    assert f_resp.usage is not None and f_resp.usage.units == Decimal("1")
    assert bad_json.value.error.code == "invalid_response"
