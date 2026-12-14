"""Firecrawl credit counting through the real ``firecrawl-py`` SDK (POLYWEBMCP-85).

Only the network is fake: ``httpx.AsyncClient`` is routed to a MockTransport
that replays the live recordings in
``polyweb-provider-mock/tests/contract/recordings/firecrawl``. The SDK's
``search`` returns a ``SearchData`` model that drops the envelope's
``creditsUsed``, so the adapter prices the search from Firecrawl's documented
billing: 2 credits per started bundle of 10 results, plus the page cost of
each web result it scraped (1 credit, +4 per LLM format, +4 for PII redaction,
lockdown or a prompt-injection check, +1 for zero data retention). Scrape
keeps reporting the vendor's own ``metadata.creditsUsed``.
"""

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from pydantic import SecretStr

from polyweb.adapters import FirecrawlAdapter
from polyweb.adapters.firecrawl import (
    firecrawl_request_credits,
    scrape_page_credits,
    search_credits,
)
from polyweb.infrastructure.resilience import ProviderOperationError
from polyweb.models.contracts import (
    CostSource,
    FetchRequest,
    SearchRequest,
    UnitKind,
    UsageOperation,
)
from polyweb.models.provider_options import FirecrawlScrapeOptions

_PROJECT = "00000000-0000-4000-8000-0000000000aa"
_RECORDINGS = (
    Path(__file__).resolve().parents[3]
    / "polyweb-provider-mock"
    / "tests"
    / "contract"
    / "recordings"
    / "firecrawl"
)
_ESTIMATED = {"estimated": True, "metering_gap": True}


def _recorded(name: str) -> dict[str, Any]:
    return json.loads((_RECORDINGS / f"{name}.json").read_text())["response_body"]


class _Vendor:
    """Firecrawl's API: answers each request with the next queued body."""

    def __init__(self) -> None:
        self.bodies: list[dict[str, Any]] = []
        self.requests: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(json.loads(request.content))
        return httpx.Response(200, json=self.bodies.pop(0))


@pytest.fixture
def vendor(monkeypatch: pytest.MonkeyPatch) -> _Vendor:
    vendor = _Vendor()
    real_client = httpx.AsyncClient

    class _RoutedClient(real_client):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs.setdefault("transport", httpx.MockTransport(vendor))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _RoutedClient)
    return vendor


class _PassThroughRunner:
    async def run(self, _provider: str, operation: Any) -> Any:
        return await operation()


def _adapter() -> FirecrawlAdapter:
    return FirecrawlAdapter(
        httpx.AsyncClient(),
        runner=cast(Any, _PassThroughRunner()),
        api_key=SecretStr("fc-test"),
    )


def _web(count: int, *, scraped: bool = False, credits_used: int | None = None) -> dict[str, Any]:
    results = []
    for index in range(count):
        url = f"https://example.com/{index}"
        item: dict[str, Any] = {"url": url, "title": f"Result {index}", "position": index + 1}
        if scraped:
            # A scraped result is a v2 document: content plus page metadata.
            item |= {
                "markdown": "# page",
                "metadata": {"url": url, "sourceURL": url, "title": f"Result {index}"},
            }
        results.append(item)
    body: dict[str, Any] = {"success": True, "data": {"web": results}}
    if credits_used is not None:
        body["creditsUsed"] = credits_used
    return body


def _search(limit: int, **firecrawl: Any) -> SearchRequest:
    options = {"provider_options": {"firecrawl": firecrawl}} if firecrawl else {}
    return SearchRequest(project_id=_PROJECT, query="credits", limit=limit, **options)


# --- search: the SDK drops creditsUsed, so the adapter prices the call -----------


async def test_recorded_search_over_three_channels_charges_one_bundle(vendor: _Vendor) -> None:
    # Live capture reports creditsUsed=2 on the raw HTTP envelope; the adapter
    # preserves that vendor charge instead of falling back to estimation.
    vendor.bodies.append(_recorded("search__channels"))

    response = await _adapter().search(
        _search(1, sources=[{"type": "web"}, {"type": "news"}, {"type": "images"}])
    )

    assert response.total_results == 3
    assert response.usage is not None
    assert response.usage.provider == "firecrawl"
    assert response.usage.operation is UsageOperation.SEARCH
    assert response.usage.units == Decimal("2")
    assert response.usage.unit_kind is UnitKind.CREDIT
    assert response.usage.display_unit == "credits"
    assert response.usage.cost_usd == Decimal("0.0076")
    assert response.usage.cost_source is CostSource.ESTIMATED
    assert response.usage.metadata == {}


@pytest.mark.parametrize(
    ("field", "reported", "expected"),
    [("creditsUsed", 9, "9"), ("credits_used", 11, "11")],
)
async def test_sdk_search_and_fetch_parse_raw_credits_and_fallback_when_omitted(
    vendor: _Vendor, field: str, reported: int, expected: str
) -> None:
    search_body = _web(2, scraped=True)
    search_body[field] = reported
    vendor.bodies.append(search_body)
    search_resp = await _adapter().search(_search(2, scrape_options={"formats": ["markdown"]}))
    assert search_resp.usage is not None
    assert search_resp.usage.units == Decimal(expected)
    assert search_resp.usage.metadata == {}

    vendor.bodies.append({"success": True, "data": {"markdown": "# no credits"}})
    fetch_resp = await _adapter().fetch(
        FetchRequest(
            project_id=_PROJECT,
            url="https://example.com",
            provider_options={"firecrawl": {"formats": [{"type": "json", "prompt": "title"}]}},
        )
    )
    assert fetch_resp.usage is not None
    assert fetch_resp.usage.units == Decimal("5")
    assert fetch_resp.usage.metadata == _ESTIMATED


async def test_sdk_scrape_envelope_credits_and_request_id_win_over_document_metadata(
    vendor: _Vendor,
) -> None:
    vendor.bodies.append(
        {
            "success": True,
            "creditsUsed": 2,
            "requestId": "env-req-1",
            "data": {
                "markdown": "# page",
                "metadata": {"url": "https://example.com", "creditsUsed": 9},
            },
        }
    )
    response = await _adapter().fetch(FetchRequest(project_id=_PROJECT, url="https://example.com"))

    assert response.usage is not None
    assert response.usage.units == Decimal("2")
    assert response.usage.request_id == "env-req-1"
    assert response.usage.metadata == {}


@pytest.mark.parametrize(
    ("results", "credits"),
    [(0, "0"), (1, "2"), (10, "2"), (11, "4"), (20, "4"), (21, "6")],
)
async def test_search_without_scraping_charges_two_credits_per_started_bundle_of_ten(
    vendor: _Vendor, results: int, credits: str
) -> None:
    vendor.bodies.append(_web(results))

    response = await _adapter().search(_search(max(results, 1)))

    assert response.usage is not None
    assert response.usage.units == Decimal(credits)


@pytest.mark.parametrize(
    ("scrape_options", "credits"),
    [
        # 3 results: 2 base + 3 pages x 1 credit.
        ({"formats": ["markdown"]}, "5"),
        # JSON extraction is +4 per page: 2 + 3 x 5.
        ({"formats": [{"type": "json", "prompt": "title"}]}, "17"),
        # Two LLM formats stack: 2 + 3 x (1 + 4 + 4).
        (
            {
                "formats": [
                    "markdown",
                    {"type": "question", "question": "Who wrote it?"},
                    {"type": "highlights", "query": "pricing"},
                ]
            },
            "29",
        ),
        # Zero data retention is +1 per page: 2 + 3 x 2.
        ({"formats": ["markdown"], "zero_data_retention": True}, "8"),
        # PII redaction, lockdown and a prompt-injection check are +4 each.
        ({"formats": ["html"], "redact_pii": {"mode": "fast"}}, "17"),
        ({"formats": ["html"], "lockdown": True, "check_prompt_injection": True}, "29"),
        # Options that turn nothing on add nothing: 2 + 3 x 1.
        ({"formats": ["markdown"], "redact_pii": False, "zero_data_retention": False}, "5"),
        # Scrape options without a content format scrape nothing.
        ({"only_main_content": True}, "2"),
        ({"formats": []}, "2"),
    ],
)
async def test_scraped_search_adds_each_result_page_cost(
    vendor: _Vendor, scrape_options: dict[str, Any], credits: str
) -> None:
    vendor.bodies.append(_web(3, scraped=True))

    response = await _adapter().search(_search(3, scrape_options=scrape_options))

    assert response.usage is not None
    assert response.usage.units == Decimal(credits)
    assert response.usage.metadata == _ESTIMATED


async def test_scraped_search_charges_page_cost_for_web_results_only(vendor: _Vendor) -> None:
    body = _web(2, scraped=True)
    body["data"]["news"] = [{"url": "https://example.com/news", "title": "News"}]
    vendor.bodies.append(body)

    response = await _adapter().search(
        _search(2, sources=["web", "news"], scrape_options={"formats": ["markdown"]})
    )

    # 3 results -> 1 bundle (2 credits) + 2 scraped web pages x 1 credit.
    assert response.total_results == 3
    assert response.usage is not None
    assert response.usage.units == Decimal("4")


# --- scrape: the vendor reports its own charge -----------------------------------


@pytest.mark.parametrize(
    ("recording", "credits"), [("scrape__markdown", "1"), ("scrape__json", "5")]
)
async def test_fetch_reports_the_vendor_scrape_charge(
    vendor: _Vendor, recording: str, credits: str
) -> None:
    vendor.bodies.append(_recorded(recording))

    response = await _adapter().fetch(FetchRequest(project_id=_PROJECT, url="https://example.com"))

    assert response.usage is not None
    assert response.usage.operation is UsageOperation.FETCH
    assert response.usage.units == Decimal(credits)
    assert response.usage.unit_kind is UnitKind.CREDIT
    assert response.usage.metadata == {}


# --- estimate_cost uses the same pricing as the usage it predicts ------------------


@pytest.mark.parametrize(
    ("limit", "scrape_options", "units"),
    [
        (10, None, "2"),
        (11, None, "4"),
        (10, {"formats": ["markdown"]}, "12"),
        (10, {"formats": ["json"]}, "52"),
        (5, {"formats": ["markdown"], "zero_data_retention": True}, "12"),
    ],
)
async def test_search_estimate_prices_the_requested_limit_with_its_scrape_cost(
    limit: int, scrape_options: dict[str, Any] | None, units: str
) -> None:
    request = _search(limit, scrape_options=scrape_options) if scrape_options else _search(limit)

    estimate = await _adapter().estimate_cost(request)

    assert estimate.operation is UsageOperation.SEARCH
    assert estimate.units == Decimal(units)
    assert estimate.currency == "CREDIT"


# --- the pure pricing rules ------------------------------------------------------


def test_search_credits_combines_bundles_and_scraped_pages() -> None:
    assert search_credits(results=25, scraped=20, page_credits=Decimal("5")) == Decimal("106")
    assert search_credits(results=0, scraped=0, page_credits=Decimal("1")) == Decimal("0")


def test_scrape_page_credits_counts_each_llm_format_once() -> None:
    options = FirecrawlScrapeOptions.model_validate(
        {"formats": ["json", {"type": "json", "prompt": "again"}, "audio", "video"]}
    )

    assert scrape_page_credits(options) == Decimal("13")
    assert scrape_page_credits(None) == Decimal("0")


# --- reported charges: which envelope field wins ----------------------------------


class _EnvelopeSDK:
    """An injected SDK double that hands back raw v2 envelopes, as older SDKs did."""

    def __init__(self, envelope: dict[str, Any]) -> None:
        self.envelope = envelope

    async def search(self, **_kwargs: object) -> dict[str, Any]:
        return self.envelope

    async def scrape(self, **_kwargs: object) -> dict[str, Any]:
        return self.envelope


def _envelope_adapter(envelope: dict[str, Any]) -> FirecrawlAdapter:
    return FirecrawlAdapter(
        httpx.AsyncClient(),
        runner=cast(Any, _PassThroughRunner()),
        sdk_client=cast(Any, _EnvelopeSDK(envelope)),
    )


_ONE_RESULT = [{"url": "https://example.com/a", "title": "A"}]


@pytest.mark.parametrize(
    ("envelope", "units"),
    [
        ({"usage": {"credits": 3}, "creditsUsed": 5, "credits_used": 7}, "3"),
        ({"usage": {"credits": None}, "creditsUsed": 5, "credits_used": 7}, "5"),
        ({"creditsUsed": 5, "credits_used": 7}, "5"),
        ({"credits_used": 7}, "7"),
        ({"credits_used": 0}, "0"),
    ],
)
async def test_search_reports_the_first_vendor_charge_field_present(
    envelope: dict[str, Any], units: str
) -> None:
    adapter = _envelope_adapter({"data": _ONE_RESULT, **envelope})
    before = datetime.now(UTC)

    response = await adapter.search(_search(1))

    assert response.usage is not None
    assert response.usage.units == Decimal(units)
    assert response.usage.unit_kind is UnitKind.CREDIT
    assert response.usage.display_unit == "credits"
    assert response.usage.metadata == {}
    assert before <= response.usage.observed_at <= datetime.now(UTC)


async def test_fetch_envelope_charge_wins_over_page_metadata() -> None:
    page = {"markdown": "body", "metadata": {"credits_used": 9}}
    adapter = _envelope_adapter({"data": page, "creditsUsed": 2})

    response = await adapter.fetch(FetchRequest(project_id=_PROJECT, url="https://example.com"))

    assert response.usage is not None
    assert response.usage.units == Decimal("2")


@pytest.mark.parametrize(
    ("ids", "expected"),
    [
        ({"request_id": "req-a", "requestId": "req-b"}, "req-a"),
        ({"requestId": "req-b"}, "req-b"),
        ({}, None),
    ],
)
async def test_reported_charge_carries_the_vendor_request_id(
    ids: dict[str, str], expected: str | None
) -> None:
    adapter = _envelope_adapter({"data": _ONE_RESULT, "creditsUsed": 2, **ids})

    response = await adapter.search(_search(1))

    assert response.usage is not None
    assert response.usage.request_id == expected


@pytest.mark.parametrize("credits", ["2", True, -1, float("nan"), [2]])
async def test_a_malformed_reported_charge_is_an_invalid_response_not_free(
    credits: object,
) -> None:
    adapter = _envelope_adapter({"data": _ONE_RESULT, "creditsUsed": credits})

    with pytest.raises(ProviderOperationError) as excinfo:
        await adapter.search(_search(1))

    assert excinfo.value.error.code == "invalid_response"
    assert excinfo.value.error.retryable is False


# --- fetch estimate: page modifiers ---------------------------------------------------


@pytest.mark.parametrize(
    ("flags", "units"),
    [
        ({}, "1"),
        ({"zero_data_retention": True}, "2"),
        ({"json_extract": True}, "5"),
        ({"pdf_pages": 3}, "4"),
        ({"pdf_pages": 2, "json_extract": True, "zero_data_retention": True}, "8"),
        ({"provider_options": {"firecrawl": {"formats": ["json"], "lockdown": True}}}, "9"),
    ],
)
async def test_fetch_estimate_adds_each_page_modifier(flags: dict[str, Any], units: str) -> None:
    request = FetchRequest(project_id=_PROJECT, url="https://example.com", **flags)

    estimate = await _adapter().estimate_cost(request)

    assert estimate.operation is UsageOperation.FETCH
    assert estimate.units == Decimal(units)
    assert estimate.currency == "CREDIT"
    assert firecrawl_request_credits(request) == Decimal(units)
