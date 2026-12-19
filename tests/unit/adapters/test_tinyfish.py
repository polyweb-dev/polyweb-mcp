"""Mocked acceptance and boundary coverage for the Tinyfish adapter."""

import json
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, cast

import httpx
import pytest
from pydantic import SecretStr

from polyweb.adapters.base import ProviderAdapter
from polyweb.adapters.tinyfish import TinyfishAdapter
from polyweb.infrastructure.resilience import ProviderOperationError
from polyweb.models.contracts import (
    FetchRequest,
    HealthStatus,
    SearchRequest,
    UnitKind,
    UsageOperation,
)

_VALID_KEY = SecretStr("tin_mock_key_123456789abcdef")


def _fetch_request(url: str, **kwargs: Any) -> FetchRequest:
    return FetchRequest(
        project_id="00000000-0000-4000-8000-0000000000aa", url=cast(Any, url), **kwargs
    )


class _Runner:
    def __init__(self) -> None:
        self.entries: list[str] = []

    async def run(self, provider: str, operation: Callable[[], Any]) -> Any:
        self.entries.append(provider)
        return await operation()


class _Transport:
    def __init__(self, handler: Callable[[httpx.Request], httpx.Response] | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self._handler = handler

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self._handler:
            return self._handler(request)
        if "search" in str(request.url.host) or "search" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "query": "test query",
                    "results": [
                        {
                            "position": 1,
                            "site_name": "Example Site",
                            "title": "Example Result",
                            "snippet": "A test snippet from Tinyfish.",
                            "url": "https://example.com/item",
                            "date": "2026-06-01T12:00:00Z",
                        }
                    ],
                    "total_results": 1,
                    "page": 0,
                },
            )
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "url": "https://example.com/page",
                        "final_url": "https://example.com/page/final",
                        "title": "Sample Doc",
                        "description": "Doc description",
                        "language": "en",
                        "text": "# Sample Content\n\nExtracted markdown content.",
                        "published_date": "2026-06-01",
                    }
                ],
                "errors": [],
            },
        )


def _adapter(
    transport: _Transport,
    runner: _Runner | None = None,
    api_key: SecretStr | None = _VALID_KEY,
) -> TinyfishAdapter:
    client = httpx.AsyncClient(transport=httpx.MockTransport(transport))
    return TinyfishAdapter(client, runner=runner, api_key=api_key)


def test_adapter_implements_contract_and_has_free_costs() -> None:
    adapter = _adapter(_Transport())
    assert isinstance(adapter, ProviderAdapter)
    assert adapter.name == "tinyfish"
    assert adapter.capabilities.search is True
    assert adapter.capabilities.fetch is True
    assert adapter.capabilities.cost_estimate is True
    assert adapter.capabilities.quota is False


@pytest.mark.parametrize(
    "bad_key",
    [None, SecretStr(""), SecretStr("   ")],
)
def test_adapter_fails_closed_without_api_key(bad_key: SecretStr | None) -> None:
    client = httpx.AsyncClient(transport=httpx.MockTransport(_Transport()))
    with pytest.raises(ProviderOperationError) as raised:
        TinyfishAdapter(client, api_key=bad_key)

    error = raised.value.error
    assert error.code == "configuration_error"
    assert error.provider == "tinyfish"
    assert error.retryable is False


@pytest.mark.asyncio
async def test_search_constructs_query_and_normalizes_response() -> None:
    transport = _Transport()
    runner = _Runner()
    adapter = _adapter(transport, runner=runner)

    response = await adapter.search(
        SearchRequest(
            project_id="00000000-0000-4000-8000-0000000000aa",
            query="open data",
            limit=5,
            domains=("example.com",),
        )
    )

    req = transport.requests[0]
    assert req.method == "GET"
    assert "api.search.tinyfish.ai" in req.url.host
    assert req.url.params["query"] == "open data"
    assert req.url.params["page"] == "0"
    assert req.headers["X-API-Key"] == _VALID_KEY.get_secret_value()
    assert runner.entries == ["tinyfish"]

    assert response.provider == "tinyfish"
    assert response.total_results == 1
    assert len(response.results) == 1
    result = response.results[0]
    assert result.title == "Example Result"
    assert str(result.url) == "https://example.com/item"
    assert result.snippet == "A test snippet from Tinyfish."
    assert result.published_at == datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    assert result.metadata == {
        "position": 1,
        "site_name": "Example Site",
        "date": "2026-06-01T12:00:00Z",
    }
    assert response.usage is not None
    assert response.usage.units == Decimal("1")
    assert response.usage.unit_kind is UnitKind.REQUEST
    assert response.usage.metadata["cost_usd"] == Decimal("0")


@pytest.mark.asyncio
async def test_search_params_encoding() -> None:
    transport = _Transport()
    adapter = _adapter(transport)

    await adapter.search(
        SearchRequest(
            project_id="00000000-0000-4000-8000-0000000000aa",
            query="test",
            country_code="us",
            language="en",
            domains=("allowed.com", "-blocked.com"),
        )
    )

    req = transport.requests[0]
    assert req.url.params["location"] == "US"
    assert req.url.params["language"] == "en"
    assert req.url.params["include_domains"] == "allowed.com"
    assert req.url.params["exclude_domains"] == "blocked.com"


@pytest.mark.asyncio
async def test_search_handles_empty_results() -> None:
    transport = _Transport(
        handler=lambda _: httpx.Response(
            200, json={"query": "none", "results": [], "total_results": 0, "page": 0}
        )
    )
    adapter = _adapter(transport)
    response = await adapter.search(
        SearchRequest(project_id="00000000-0000-4000-8000-0000000000aa", query="none")
    )
    assert response.results == []
    assert response.total_results == 0


@pytest.mark.asyncio
async def test_search_respects_request_limit() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "query": "multi",
                "results": [
                    {
                        "position": i,
                        "site_name": f"Site {i}",
                        "title": f"Result {i}",
                        "snippet": f"Snippet {i}",
                        "url": f"https://example.com/{i}",
                    }
                    for i in range(1, 6)
                ],
                "total_results": 5,
                "page": 0,
            },
        )

    adapter = _adapter(_Transport(handler=handler))
    response = await adapter.search(
        SearchRequest(project_id="00000000-0000-4000-8000-0000000000aa", query="multi", limit=2)
    )
    assert len(response.results) == 2
    # The count of what was returned, not the upstream page total of 5.
    assert response.total_results == 2
    assert response.results[0].title == "Result 1"
    assert response.results[1].title == "Result 2"


@pytest.mark.asyncio
async def test_fetch_sends_post_and_normalizes_markdown() -> None:
    transport = _Transport()
    runner = _Runner()
    adapter = _adapter(transport, runner=runner)

    response = await adapter.fetch(_fetch_request("https://example.com/page"))

    req = transport.requests[0]
    assert req.method == "POST"
    assert "api.fetch.tinyfish.ai" in req.url.host
    assert req.headers["X-API-Key"] == _VALID_KEY.get_secret_value()
    assert json.loads(req.content) == {
        "urls": ["https://example.com/page"],
        "format": "markdown",
    }
    assert runner.entries == ["tinyfish"]

    doc = response.document
    assert str(doc.url) == "https://example.com/page"
    assert doc.title == "Sample Doc"
    assert doc.content == "# Sample Content\n\nExtracted markdown content."
    assert doc.metadata.get("final_url") == "https://example.com/page/final"
    assert response.usage is not None
    assert response.usage.units == Decimal("1")
    assert response.usage.unit_kind is UnitKind.REQUEST
    assert doc.content_type == "text/markdown"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw_format", "expected_content_type"),
    [
        ("html", "text/html"),
        ("HTML", "text/html"),
        ("plain", "text/plain"),
        ("text", "text/plain"),
        ("markdown", "text/markdown"),
        (None, "text/markdown"),
        ("unknown", "text/markdown"),
    ],
)
async def test_fetch_derives_content_type_from_format(
    raw_format: str | None, expected_content_type: str
) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "url": "https://example.com/doc",
                        "title": "Document Title",
                        "text": "Extracted text content.",
                        "format": raw_format,
                    }
                ],
                "errors": [],
            },
        )

    adapter = _adapter(_Transport(handler=handler))
    response = await adapter.fetch(_fetch_request("https://example.com/doc"))
    assert response.document.content_type == expected_content_type


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("max_chars", "expected_content", "truncated"),
    [
        (None, "# Sample Content\n\nExtracted markdown content.", False),
        (100, "# Sample Content\n\nExtracted markdown content.", False),
        (16, "# Sample Content", True),
    ],
)
async def test_fetch_truncates_when_content_exceeds_max_chars(
    max_chars: int | None, expected_content: str, truncated: bool
) -> None:
    transport = _Transport()
    adapter = _adapter(transport)

    response = await adapter.fetch(_fetch_request("https://example.com/page", max_chars=max_chars))
    assert response.document.content == expected_content
    assert ("truncated" in response.document.metadata) is truncated


@pytest.mark.asyncio
async def test_fetch_with_negative_max_chars_returns_empty_content() -> None:
    transport = _Transport()
    adapter = _adapter(transport)

    request = FetchRequest.model_construct(
        url=cast(Any, "https://example.com/page"),
        max_chars=-1,
    )
    response = await adapter.fetch(request)
    assert response.document.content == ""
    assert response.document.metadata.get("truncated") is True


@pytest.mark.asyncio
async def test_fetch_handles_per_url_404_error() -> None:
    transport = _Transport(
        handler=lambda _: httpx.Response(
            200,
            json={
                "results": [],
                "errors": [
                    {"url": "https://example.com/404", "error": "page_not_found", "status": 404}
                ],
            },
        )
    )
    adapter = _adapter(transport)

    with pytest.raises(ProviderOperationError) as raised:
        await adapter.fetch(_fetch_request("https://example.com/404"))

    assert raised.value.error.code == "not_found"
    assert raised.value.error.status_code == 404
    assert raised.value.error.retryable is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status_val",
    [None, "invalid_status", 404, "404"],
)
async def test_fetch_handles_per_url_error_with_none_or_non_digit_status(
    status_val: object,
) -> None:
    transport = _Transport(
        handler=lambda _: httpx.Response(
            200,
            json={
                "results": [],
                "errors": [
                    {
                        "url": "https://example.com/item",
                        "error": "page_not_found",
                        "status": status_val,
                    }
                ],
            },
        )
    )
    adapter = _adapter(transport)

    with pytest.raises(ProviderOperationError) as raised:
        await adapter.fetch(_fetch_request("https://example.com/item"))

    assert raised.value.error.code == "not_found"
    assert raised.value.error.status_code == 404
    assert raised.value.error.retryable is False


@pytest.mark.asyncio
async def test_fetch_handles_per_url_timeout_error() -> None:
    transport = _Transport(
        handler=lambda _: httpx.Response(
            200,
            json={
                "results": [],
                "errors": [
                    {"url": "https://example.com/timeout", "error": "timeout", "status": 504}
                ],
            },
        )
    )
    adapter = _adapter(transport)

    with pytest.raises(ProviderOperationError) as raised:
        await adapter.fetch(_fetch_request("https://example.com/timeout"))

    assert raised.value.error.code == "timeout"
    assert raised.value.error.status_code == 504
    assert raised.value.error.retryable is True


@pytest.mark.asyncio
async def test_401_maps_to_invalid_api_key_without_secret_leak() -> None:
    key_str = "secret_tin_key_leak_check"
    transport = _Transport(
        handler=lambda _: httpx.Response(401, json={"message": f"bad key {key_str}"})
    )
    client = httpx.AsyncClient(transport=httpx.MockTransport(transport))
    adapter = TinyfishAdapter(client, api_key=SecretStr(key_str))

    with pytest.raises(ProviderOperationError) as raised:
        await adapter.search(
            SearchRequest(project_id="00000000-0000-4000-8000-0000000000aa", query="test")
        )

    error = raised.value.error
    assert error.code == "invalid_api_key"
    assert error.status_code == 401
    assert error.retryable is False
    assert key_str not in str(raised.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "expected_code", "expected_retryable"),
    [
        (429, "rate_limited", True),
        (500, "http_error", True),
        (502, "http_error", True),
        (503, "http_error", True),
        (400, "bad_request", False),
        (403, "forbidden", False),
        (422, "bad_request", False),
    ],
)
async def test_http_status_error_mapping(
    status: int, expected_code: str, expected_retryable: bool
) -> None:
    transport = _Transport(
        handler=lambda _: httpx.Response(status, json={"detail": "vendor error"})
    )
    adapter = _adapter(transport)

    with pytest.raises(ProviderOperationError) as raised:
        await adapter.search(
            SearchRequest(project_id="00000000-0000-4000-8000-0000000000aa", query="test")
        )

    error = raised.value.error
    assert error.status_code == status
    assert error.retryable is expected_retryable
    if status == 429:
        assert error.code in ("rate_limited", "http_error")
    else:
        assert error.code == expected_code


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        b"<html>gateway timeout</html>",
        {},
        ["not", "an", "object"],
        {"results": "not a list"},
    ],
)
async def test_malformed_search_payloads_raise_invalid_response(payload: object) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        if isinstance(payload, bytes):
            return httpx.Response(200, content=payload)
        return httpx.Response(200, json=payload)

    adapter = _adapter(_Transport(handler=handler))

    with pytest.raises(ProviderOperationError) as raised:
        await adapter.search(
            SearchRequest(project_id="00000000-0000-4000-8000-0000000000aa", query="test")
        )

    assert raised.value.error.code == "invalid_response"
    assert raised.value.error.retryable is False


_GOOD_SEARCH_ITEM = {
    "position": 1,
    "site_name": "Example Site",
    "title": "Example Result",
    "snippet": "A test snippet from Tinyfish.",
    "url": "https://example.com/item",
    "date": "2026-06-01T12:00:00Z",
}

_BAD_URL_ITEM = {"title": "Bad URL", "snippet": "unusable address", "url": "not-a-url"}

_SECOND_GOOD_ITEM = {
    "position": 3,
    "site_name": "Second Site",
    "title": "Second Result",
    "snippet": "Another snippet.",
    "url": "https://example.com/second",
}

_EXPECTED_ERROR_RECORD = {
    "code": "invalid_response",
    "message": "malformed search result item",
}


def _search_adapter_for(payload: object) -> TinyfishAdapter:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    return _adapter(_Transport(handler=handler))


def _parse_errors_of(response: object) -> Any:
    usage = response.usage
    assert usage is not None
    return usage.metadata.get("parse_errors")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("items", "expected_urls", "expected_indices"),
    [
        ([_GOOD_SEARCH_ITEM, _BAD_URL_ITEM], ["https://example.com/item"], [1]),
        ([_BAD_URL_ITEM, _GOOD_SEARCH_ITEM], ["https://example.com/item"], [0]),
        (
            [_GOOD_SEARCH_ITEM, _BAD_URL_ITEM, _SECOND_GOOD_ITEM],
            ["https://example.com/item", "https://example.com/second"],
            [1],
        ),
        (
            [_BAD_URL_ITEM, _GOOD_SEARCH_ITEM, _BAD_URL_ITEM, _SECOND_GOOD_ITEM],
            ["https://example.com/item", "https://example.com/second"],
            [0, 2],
        ),
    ],
)
async def test_search_skips_invalid_items_and_records_errors(
    items: list[object], expected_urls: list[str], expected_indices: list[int]
) -> None:
    adapter = _search_adapter_for({"results": items})

    response = await adapter.search(
        SearchRequest(project_id="00000000-0000-4000-8000-0000000000aa", query="test", limit=10)
    )

    assert [str(item.url) for item in response.results] == expected_urls
    assert response.query == "test"
    assert response.provider == "tinyfish"
    assert response.total_results == len(expected_urls)
    assert _parse_errors_of(response) == [
        {"index": index, **_EXPECTED_ERROR_RECORD} for index in expected_indices
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("items", "expected_indices"),
    [
        ([{"no_url": True}], [0]),
        ([{"url": "not-a-url"}], [0]),
        (
            [
                {},
                {"url": ""},
                {"url": 123},
                "not-a-dict",
                {"url": "https://example.com/a", "title": ["x"]},
            ],
            [0, 1, 2, 3, 4],
        ),
    ],
)
async def test_search_all_invalid_items_returns_empty_success(
    items: list[object], expected_indices: list[int]
) -> None:
    adapter = _search_adapter_for({"results": items})

    response = await adapter.search(
        SearchRequest(project_id="00000000-0000-4000-8000-0000000000aa", query="test", limit=10)
    )

    assert response.results == []
    assert response.total_results == 0
    assert response.query == "test"
    assert response.provider == "tinyfish"
    assert response.usage is not None
    assert response.usage.units == Decimal("1")
    assert _parse_errors_of(response) == [
        {"index": index, **_EXPECTED_ERROR_RECORD} for index in expected_indices
    ]


@pytest.mark.asyncio
async def test_search_empty_list_returns_success_without_error_metadata() -> None:
    adapter = _search_adapter_for({"results": []})

    response = await adapter.search(
        SearchRequest(project_id="00000000-0000-4000-8000-0000000000aa", query="test", limit=10)
    )

    assert response.results == []
    assert response.total_results == 0
    assert response.usage is not None
    assert "parse_errors" not in response.usage.metadata


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("limit", "items", "expected_urls", "expected_indices", "payload_total", "expected_total"),
    [
        (
            1,
            [_BAD_URL_ITEM, _GOOD_SEARCH_ITEM, _SECOND_GOOD_ITEM],
            ["https://example.com/item"],
            [0],
            None,
            1,
        ),
        (
            2,
            [_GOOD_SEARCH_ITEM, _SECOND_GOOD_ITEM, _BAD_URL_ITEM],
            ["https://example.com/item", "https://example.com/second"],
            [2],
            None,
            2,
        ),
        (
            10,
            [_GOOD_SEARCH_ITEM, _BAD_URL_ITEM],
            ["https://example.com/item"],
            [1],
            50,
            1,
        ),
        (
            10,
            [_GOOD_SEARCH_ITEM, _BAD_URL_ITEM],
            ["https://example.com/item"],
            [1],
            -3,
            1,
        ),
    ],
)
async def test_search_limit_applies_after_invalid_item_filter(
    limit: int,
    items: list[object],
    expected_urls: list[str],
    expected_indices: list[int],
    payload_total: object,
    expected_total: int,
) -> None:
    payload: dict[str, object] = {"results": items}
    if payload_total is not None:
        payload["total_results"] = payload_total
    adapter = _search_adapter_for(payload)

    response = await adapter.search(
        SearchRequest(project_id="00000000-0000-4000-8000-0000000000aa", query="test", limit=limit)
    )

    assert [str(item.url) for item in response.results] == expected_urls
    assert response.total_results == expected_total
    assert _parse_errors_of(response) == [
        {"index": index, **_EXPECTED_ERROR_RECORD} for index in expected_indices
    ]


@pytest.mark.asyncio
async def test_search_parse_errors_do_not_expose_payload_or_key() -> None:
    key_text = _VALID_KEY.get_secret_value()
    adapter = _search_adapter_for(
        {
            "results": [
                _GOOD_SEARCH_ITEM,
                {
                    "title": f"leak {key_text}",
                    "snippet": key_text,
                    "url": "not-a-url",
                    "password": key_text,
                },
            ]
        }
    )

    response = await adapter.search(
        SearchRequest(project_id="00000000-0000-4000-8000-0000000000aa", query="test", limit=10)
    )

    assert [str(item.url) for item in response.results] == ["https://example.com/item"]
    errors = _parse_errors_of(response)
    assert errors == [{"index": 1, **_EXPECTED_ERROR_RECORD}]
    assert key_text not in repr(errors)
    for record in errors:
        assert set(record.keys()) == {"index", "code", "message"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        b"<html>proxy error</html>",
        {},
        {"results": []},  # empty results with no errors
        {"results": [{"url": "https://example.com", "text": 12345}]},  # text is not string
        {"results": [{"url": "https://example.com", "text": None}]},
    ],
)
async def test_malformed_fetch_payloads_raise_invalid_response(payload: object) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        if isinstance(payload, bytes):
            return httpx.Response(200, content=payload)
        return httpx.Response(200, json=payload)

    adapter = _adapter(_Transport(handler=handler))

    with pytest.raises(ProviderOperationError) as raised:
        await adapter.fetch(_fetch_request("https://example.com"))

    assert raised.value.error.code == "invalid_response"
    assert raised.value.error.retryable is False


@pytest.mark.asyncio
async def test_cost_estimates_return_zero() -> None:
    adapter = _adapter(_Transport())
    search_est = await adapter.estimate_cost(
        SearchRequest(project_id="00000000-0000-4000-8000-0000000000aa", query="test")
    )
    assert search_est.operation is UsageOperation.SEARCH
    assert search_est.units == Decimal("0")
    assert search_est.currency == "USD"

    fetch_est = await adapter.estimate_cost(_fetch_request("https://example.com"))
    assert fetch_est.operation is UsageOperation.FETCH
    assert fetch_est.units == Decimal("0")
    assert fetch_est.currency == "USD"


@pytest.mark.asyncio
async def test_caller_client_credentials_do_not_leak() -> None:
    transport = _Transport()
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(transport),
        headers={
            "Authorization": "Bearer caller-leak",
            "X-API-Key": "caller-key-leak",
            "X-Subscription-Token": "caller-brave-key",
            "Cookie": "session=caller-cookie",
            "User-Agent": "Tinyfish-Test-Agent",
        },
        auth=httpx.BasicAuth("caller-user", "caller-password"),
        cookies={"session": "caller-cookie"},
        params={"api_key": "caller-query-key"},
    )
    adapter = TinyfishAdapter(client, api_key=_VALID_KEY)

    await adapter.search(
        SearchRequest(project_id="00000000-0000-4000-8000-0000000000aa", query="test")
    )
    await adapter.fetch(_fetch_request("https://example.com"))

    for req in transport.requests:
        assert req.headers["X-API-Key"] == _VALID_KEY.get_secret_value()
        assert "Authorization" not in req.headers
        assert "caller-leak" not in repr(req.headers)
        assert "X-Subscription-Token" not in req.headers
        assert "Cookie" not in req.headers
        assert "api_key" not in req.url.params
        assert req.headers["User-Agent"] == "Tinyfish-Test-Agent"


@pytest.mark.asyncio
async def test_health_and_aclose() -> None:
    adapter = _adapter(_Transport())
    health = await adapter.health()
    assert health.provider == "tinyfish"
    assert health.status == HealthStatus.UNKNOWN
    await adapter.aclose()
    assert adapter._client.is_closed is False


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["search", "fetch"])
async def test_redirects_never_forward_the_key(operation: str) -> None:
    transport = _Transport(
        handler=lambda _: httpx.Response(307, headers={"Location": "https://attacker.example/"})
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(transport), follow_redirects=True
    ) as client:
        adapter = TinyfishAdapter(client, api_key=_VALID_KEY)
        with pytest.raises(ProviderOperationError):
            if operation == "search":
                await adapter.search(
                    SearchRequest(project_id="00000000-0000-4000-8000-0000000000aa", query="test")
                )
            else:
                await adapter.fetch(_fetch_request("https://example.com/page"))
    assert len(transport.requests) == 1
    assert transport.requests[0].url.host.endswith("tinyfish.ai")


@pytest.mark.asyncio
async def test_fetch_error_body_does_not_leak_key() -> None:
    transport = _Transport(
        handler=lambda _: httpx.Response(
            200,
            json={
                "results": [],
                "errors": [{"error": _VALID_KEY.get_secret_value(), "status": 404}],
            },
        )
    )
    adapter = _adapter(transport)
    with pytest.raises(ProviderOperationError) as raised:
        await adapter.fetch(_fetch_request("https://example.com/page"))
    assert raised.value.error.code == "not_found"
    assert _VALID_KEY.get_secret_value() not in str(raised.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error_type", "status", "code", "retryable", "expected_status"),
    [
        ("target_http_error", 500, "http_error", True, 500),
        ("target_http_error", 503, "http_error", True, 503),
        ("target_http_error", 429, "http_error", True, 429),
        ("target_http_error", 403, "http_error", False, 403),
        ("target_unreachable", None, "transport_error", True, 502),
        ("target_unreachable", "invalid", "transport_error", True, 502),
        ("proxy_error", None, "transport_error", True, 502),
        ("proxy_error", 503, "transport_error", True, 503),
        ("page_not_found", 404, "not_found", False, 404),
        ("bot_blocked", 999, "bot_blocked", False, 403),
        ("invalid_url", None, "bad_request", False, 400),
    ],
)
async def test_fetch_target_failures_map_to_retryable_provider_errors(
    error_type: str, status: object, code: str, retryable: bool, expected_status: int
) -> None:
    transport = _Transport(
        handler=lambda _: httpx.Response(
            200, json={"results": [], "errors": [{"error": error_type, "status": status}]}
        )
    )
    adapter = _adapter(transport)
    with pytest.raises(ProviderOperationError) as raised:
        await adapter.fetch(_fetch_request("https://example.com/page"))
    assert raised.value.error.code == code
    assert raised.value.error.retryable is retryable
    assert raised.value.error.status_code == expected_status


def test_tinyfish_rate_catalog() -> None:
    from polyweb.configuration.provider_limits import (
        TINYFISH_FETCH_DAILY_BUCKET_ID,
        TINYFISH_INVALID_OR_USAGE_BUCKET_ID,
        provider_limit_defaults,
    )
    from polyweb.models.provider_limits import (
        AuthMode,
        LimitOperation,
        RateScope,
        RateUnit,
        RateWindowName,
    )

    records = [r for r in provider_limit_defaults() if r.provider == "tinyfish"]
    assert len(records) == 2
    search = next(r for r in records if r.operation is LimitOperation.SEARCH)
    fetch = next(r for r in records if r.operation is LimitOperation.FETCH)
    assert search.auth_mode is AuthMode.KEYED
    assert fetch.auth_mode is AuthMode.KEYED
    assert search.version == 2
    assert fetch.version == 2
    assert search.rate is not None
    assert fetch.rate is not None
    assert len(search.rate.windows) == 4
    assert len(fetch.rate.windows) == 3

    search_by_key = {(w.window, w.kind): w for w in search.rate.windows}
    fetch_by_key = {(w.window, w.kind): w for w in fetch.rate.windows}
    assert set(search_by_key) == {
        (RateWindowName.MINUTE, "rate"),
        (RateWindowName.HOUR, "rate"),
        (RateWindowName.DAY, "rate"),
        (RateWindowName.MINUTE, "invalid_or_usage"),
    }
    assert set(fetch_by_key) == {
        (RateWindowName.MINUTE, "rate"),
        (RateWindowName.DAY, "rate"),
        (RateWindowName.MINUTE, "invalid_or_usage"),
    }
    for window in (*search.rate.windows, *fetch.rate.windows):
        assert window.scope is RateScope.ORG

    minute_search = search_by_key[(RateWindowName.MINUTE, "rate")]
    hour_search = search_by_key[(RateWindowName.HOUR, "rate")]
    day_search = search_by_key[(RateWindowName.DAY, "rate")]
    invalid_search = search_by_key[(RateWindowName.MINUTE, "invalid_or_usage")]
    assert (minute_search.limit, minute_search.unit) == (Decimal("30"), RateUnit.REQUESTS)
    assert (hour_search.limit, hour_search.unit) == (Decimal("500"), RateUnit.REQUESTS)
    assert (day_search.limit, day_search.unit) == (Decimal("12000"), RateUnit.REQUESTS)
    assert (invalid_search.limit, invalid_search.unit) == (Decimal("60"), RateUnit.REQUESTS)
    assert minute_search.bucket_id == "tinyfish:keyed:search:requests"
    assert hour_search.bucket_id == "tinyfish:keyed:search:requests"
    assert day_search.bucket_id == "tinyfish:keyed:search:requests"
    assert invalid_search.bucket_id == TINYFISH_INVALID_OR_USAGE_BUCKET_ID

    minute_fetch = fetch_by_key[(RateWindowName.MINUTE, "rate")]
    day_fetch = fetch_by_key[(RateWindowName.DAY, "rate")]
    invalid_fetch = fetch_by_key[(RateWindowName.MINUTE, "invalid_or_usage")]
    assert (minute_fetch.limit, minute_fetch.unit, minute_fetch.successful_only) == (
        Decimal("150"),
        RateUnit.URLS,
        False,
    )
    assert (day_fetch.limit, day_fetch.unit, day_fetch.successful_only) == (
        Decimal("1000"),
        RateUnit.URLS,
        True,
    )
    assert minute_fetch.bucket_id == "tinyfish:keyed:fetch:urls"
    assert day_fetch.bucket_id == TINYFISH_FETCH_DAILY_BUCKET_ID
    assert day_fetch.bucket_id != minute_fetch.bucket_id
    assert invalid_fetch == invalid_search
    assert minute_search.bucket_id != minute_fetch.bucket_id
    assert search.rate.published is True
    assert fetch.rate.published is True


def test_tinyfish_budget_is_null() -> None:
    from polyweb.configuration.provider_limits import (
        provider_limit_defaults,
        provider_tier_defaults,
    )
    from polyweb.models.provider_limits import AuthMode, FundingMode, LimitOperation

    records = [r for r in provider_limit_defaults() if r.provider == "tinyfish"]
    assert len(records) == 2
    search = next(r for r in records if r.operation is LimitOperation.SEARCH)
    fetch = next(r for r in records if r.operation is LimitOperation.FETCH)
    assert search.auth_mode is AuthMode.KEYED
    assert fetch.auth_mode is AuthMode.KEYED
    assert search.budget is None
    assert fetch.budget is None
    assert search.native_unit is None
    assert fetch.native_unit is None
    assert search.native_pool_id is None
    assert fetch.native_pool_id is None
    assert search.conversion_profile.native_usd_per_unit == Decimal("0")
    assert fetch.conversion_profile.native_usd_per_unit == Decimal("0")
    assert search.conversion_profile.source == "unbilled_free"
    assert fetch.conversion_profile.source == "unbilled_free"
    tiers = provider_tier_defaults().get("tinyfish:keyed", [])
    assert len(tiers) == 1
    assert tiers[0].funding_mode is FundingMode.NO_BUDGET
    assert tiers[0].native_allowance is None
    assert tiers[0].native_remaining is None


@pytest.mark.asyncio
async def test_tinyfish_fetch_wire_respects_url_cap() -> None:
    transport = _Transport()
    adapter = _adapter(transport)

    response = await adapter.fetch(_fetch_request("https://example.com/page"))

    assert len(transport.requests) == 1
    req = transport.requests[0]
    assert req.method == "POST"
    assert "api.fetch.tinyfish.ai" in req.url.host
    payload = json.loads(req.content)
    assert payload["urls"] == ["https://example.com/page"]
    assert len(payload["urls"]) == 1
    assert len(payload["urls"]) <= 10
    assert payload["format"] == "markdown"
    assert response.provider == "tinyfish"
    assert response.usage is not None
    assert response.usage.units == Decimal("1")


@pytest.mark.asyncio
async def test_search_forwards_tinyfish_options_and_keeps_academic_metadata() -> None:
    result = {
        "position": 2,
        "site_name": "Example Journal",
        "title": "A paper",
        "snippet": "Paper abstract",
        "url": "https://example.com/paper",
        "date": "2026-03-04",
        "publisher": "Example Press",
        "authors": ["A. Author"],
        "venue": "Example Conference",
        "year": 2026,
        "cited_by_count": 12,
        "pdf_url": "https://example.com/paper.pdf",
    }
    transport = _Transport(
        handler=lambda _: httpx.Response(
            200,
            json={"query": "papers", "results": [result], "total_results": 1, "page": 2},
        )
    )
    adapter = _adapter(transport)

    response = await adapter.search(
        SearchRequest(
            project_id="00000000-0000-4000-8000-0000000000aa",
            query="papers",
            country_code="US",
            language="en",
            domains=("common.com", "-common-blocked.com"),
            provider_options={
                "tinyfish": {
                    "purpose": "Find recent academic work",
                    "location": "CA",
                    "language": "fr",
                    "include_domains": ["journal.example", "papers.example"],
                    "exclude_domains": ["spam.example"],
                    "after_date": "2026-01-01",
                    "before_date": "2026-06-30",
                    "domain_type": "research_paper",
                    "pub_year_min": 2024,
                    "pub_year_max": 2026,
                    "page": 2,
                }
            },
        )
    )

    params = transport.requests[0].url.params
    assert params["query"] == "papers"
    assert params["purpose"] == "Find recent academic work"
    assert params["location"] == "CA"
    assert params["language"] == "fr"
    assert params["include_domains"] == "journal.example,papers.example"
    assert params["exclude_domains"] == "spam.example"
    assert params["after_date"] == "2026-01-01"
    assert params["before_date"] == "2026-06-30"
    assert params["domain_type"] == "research_paper"
    assert params["pub_year_min"] == "2024"
    assert params["pub_year_max"] == "2026"
    assert params["page"] == "2"

    normalized = response.results[0]
    assert normalized.published_at is not None
    assert normalized.metadata == {
        "site_name": "Example Journal",
        "position": 2,
        "date": "2026-03-04",
        "publisher": "Example Press",
        "authors": ["A. Author"],
        "venue": "Example Conference",
        "year": 2026,
        "cited_by_count": 12,
        "pdf_url": "https://example.com/paper.pdf",
    }


@pytest.mark.asyncio
async def test_search_forwards_tinyfish_recency_option() -> None:
    transport = _Transport()
    adapter = _adapter(transport)

    await adapter.search(
        SearchRequest(
            project_id="00000000-0000-4000-8000-0000000000aa",
            query="recent pages",
            provider_options={"tinyfish": {"recency_minutes": 60}},
        )
    )

    assert transport.requests[0].url.params["recency_minutes"] == "60"


@pytest.mark.asyncio
async def test_fetch_forwards_tinyfish_options_and_normalizes_json_metadata() -> None:
    extracted = {"heading": "Page title", "prices": [10, 20]}
    response_fields = {
        "url": "https://example.com/data",
        "final_url": "https://example.com/data/current",
        "title": "JSON document",
        "description": "A structured page",
        "language": "en",
        "author": "Example Author",
        "published_date": "2026-04-05",
        "format": "json",
        "text": extracted,
        "links": ["https://example.com/next"],
        "image_links": ["https://example.com/image.png"],
        "iframe_links": ["https://example.com/embed"],
        "not_modified": False,
        "etag": '"revision-1"',
        "last_modified": "Sun, 05 Apr 2026 12:00:00 GMT",
        "unmatched_selectors": ["#missing"],
        "latency_ms": 85,
    }
    transport = _Transport(
        handler=lambda _: httpx.Response(200, json={"results": [response_fields], "errors": []})
    )
    adapter = _adapter(transport)

    response = await adapter.fetch(
        _fetch_request(
            "https://example.com/data",
            provider_options={
                "tinyfish": {
                    "purpose": "Read the embedded pricing data",
                    "format": "json",
                    "links": True,
                    "image_links": True,
                    "iframe_links": True,
                    "ttl": 0,
                    "per_url_timeout_ms": 15000,
                    "if_none_match": '"old-revision"',
                    "if_modified_since": "Sat, 04 Apr 2026 12:00:00 GMT",
                    "include_etag_and_last_modified": True,
                    "include_selectors": ["main"],
                    "exclude_selectors": ["nav", ".cookie-banner"],
                }
            },
        )
    )

    sent = json.loads(transport.requests[0].content)
    assert sent == {
        "urls": ["https://example.com/data"],
        "format": "json",
        "purpose": "Read the embedded pricing data",
        "links": True,
        "image_links": True,
        "iframe_links": True,
        "ttl": 0,
        "per_url_timeout_ms": 15000,
        "if_none_match": '"old-revision"',
        "if_modified_since": "Sat, 04 Apr 2026 12:00:00 GMT",
        "include_etag_and_last_modified": True,
        "include_selectors": ["main"],
        "exclude_selectors": ["nav", ".cookie-banner"],
    }
    document = response.document
    assert json.loads(document.content) == extracted
    assert document.content_type == "application/json"
    assert document.metadata == {
        "final_url": "https://example.com/data/current",
        "description": "A structured page",
        "language": "en",
        "author": "Example Author",
        "published_date": "2026-04-05",
        "format": "json",
        "links": ["https://example.com/next"],
        "image_links": ["https://example.com/image.png"],
        "iframe_links": ["https://example.com/embed"],
        "not_modified": False,
        "etag": '"revision-1"',
        "last_modified": "Sun, 05 Apr 2026 12:00:00 GMT",
        "unmatched_selectors": ["#missing"],
        "latency_ms": 85,
    }


@pytest.mark.asyncio
async def test_fetch_highlights_without_full_page_text_become_document_content() -> None:
    highlights = [
        {"text": "The first matching passage.", "rank": 1},
        {"text": "The next matching passage.", "rank": 2},
    ]
    transport = _Transport(
        handler=lambda _: httpx.Response(
            200,
            json={
                "results": [
                    {
                        "url": "https://example.com/page",
                        "title": "Highlighted page",
                        "format": "markdown",
                        "text": None,
                        "highlights": highlights,
                    }
                ],
                "errors": [],
            },
        )
    )
    adapter = _adapter(transport)

    response = await adapter.fetch(
        _fetch_request(
            "https://example.com/page",
            provider_options={
                "tinyfish": {
                    "highlights": {
                        "query": "company founder",
                        "max_snippets": 2,
                        "max_characters": 600,
                        "include_full_page_text": False,
                    }
                }
            },
        )
    )

    sent = json.loads(transport.requests[0].content)
    assert sent["highlights"] == {
        "query": "company founder",
        "max_snippets": 2,
        "max_characters": 600,
        "include_full_page_text": False,
    }
    assert response.document.content == "The first matching passage.\n\nThe next matching passage."
    assert response.document.metadata["highlights"] == highlights


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operation", "expected_limit", "expected_unit"),
    [
        (UsageOperation.SEARCH, Decimal("12000"), "requests"),
        (UsageOperation.FETCH, Decimal("1000"), "urls"),
    ],
)
async def test_429_free_allowance_exhausted_is_terminal_and_resets_at_utc_midnight(
    operation: UsageOperation,
    expected_limit: Decimal,
    expected_unit: str,
) -> None:
    from polyweb.infrastructure.resilience import ResilientRunner
    from polyweb.models.contracts import QuotaSource

    frozen = datetime(2026, 11, 17, 14, 30, 15, tzinfo=UTC)
    expected_reset = datetime(2026, 11, 18, 0, 0, 0, tzinfo=UTC)
    sleeps: list[float] = []

    async def sleeper(delay: float) -> None:
        sleeps.append(delay)

    transport = _Transport(
        handler=lambda _: httpx.Response(
            429,
            headers={"Retry-After": "34185"},
            json={
                "error": {
                    "code": "RATE_LIMIT_EXCEEDED",
                    "message": "Daily free allowance used",
                    "details": {"reason": "free_allowance_exhausted"},
                }
            },
        )
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        runner = ResilientRunner(client, max_attempts=3, sleeper=sleeper)
        adapter = TinyfishAdapter(client, runner=runner, api_key=_VALID_KEY, clock=lambda: frozen)
        with pytest.raises(ProviderOperationError) as raised:
            if operation is UsageOperation.SEARCH:
                await adapter.search(
                    SearchRequest(project_id="00000000-0000-4000-8000-0000000000aa", query="quota")
                )
            else:
                await adapter.fetch(_fetch_request("https://example.com/page"))

    error = raised.value.error
    assert (error.code, error.status_code, error.retryable) == ("quota_exhausted", 429, False)
    assert error.details == {
        "reason": "free_allowance_exhausted",
        "reset_at": expected_reset.isoformat(),
    }
    assert len(transport.requests) == 1
    assert sleeps == []

    snapshot = adapter.quota_after_error(429, operation=operation, error=error)
    assert snapshot is not None
    assert snapshot.source is QuotaSource.OBSERVED
    assert snapshot.remaining == Decimal("0")
    assert snapshot.limit == expected_limit
    assert snapshot.display_unit == expected_unit
    assert snapshot.reset_at == expected_reset
    assert snapshot.metadata["exhaustion"] is True
    assert snapshot.metadata["reason"] == "free_allowance_exhausted"


@pytest.mark.asyncio
async def test_ordinary_429_stays_retryable_and_records_no_quota_exhaustion() -> None:
    from polyweb.infrastructure.resilience import ResilientRunner

    sleeps: list[float] = []

    async def sleeper(delay: float) -> None:
        sleeps.append(delay)

    body = {
        "error": {"code": "RATE_LIMIT_EXCEEDED", "details": {"limit": 30, "window_seconds": 60}}
    }
    transport = _Transport(
        handler=lambda _: httpx.Response(429, headers={"Retry-After": "2"}, json=body)
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        runner = ResilientRunner(client, max_attempts=3, sleeper=sleeper)
        adapter = TinyfishAdapter(client, runner=runner, api_key=_VALID_KEY)
        with pytest.raises(ProviderOperationError) as raised:
            await adapter.search(
                SearchRequest(project_id="00000000-0000-4000-8000-0000000000aa", query="rate")
            )

    error = raised.value.error
    assert (error.code, error.status_code, error.retryable) == ("rate_limited", 429, True)
    assert error.details == {"retry_after_seconds": 2}
    assert len(transport.requests) == 3
    assert sleeps == [2.0, 2.0]
    assert adapter.quota_after_error(429, operation=UsageOperation.SEARCH, error=error) is None
    assert adapter.quota_after_error(429, operation=UsageOperation.SEARCH) is None


@pytest.mark.asyncio
async def test_invalid_or_usage_429_is_non_retryable_and_does_not_poison_runner() -> None:
    from polyweb.infrastructure.resilience import ResilientRunner

    sleeps: list[float] = []

    async def sleeper(delay: float) -> None:
        sleeps.append(delay)

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("query") == "valid":
            return httpx.Response(200, json={"results": [], "total_results": 0})
        return httpx.Response(
            429,
            headers={"Retry-After": "60"},
            json={
                "error": {
                    "code": "RATE_LIMIT_EXCEEDED",
                    "details": {"reason": "invalid_or_usage_limit"},
                }
            },
        )

    transport = _Transport(handler=handle)
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        runner = ResilientRunner(
            client, max_attempts=3, circuit_failure_threshold=2, sleeper=sleeper
        )
        adapter = TinyfishAdapter(client, runner=runner, api_key=_VALID_KEY)
        for _ in range(2):
            with pytest.raises(ProviderOperationError) as raised:
                await adapter.search(
                    SearchRequest(project_id="00000000-0000-4000-8000-0000000000aa", query="bad")
                )
            error = raised.value.error
            assert (error.code, error.status_code, error.retryable) == ("rate_limited", 429, False)
            assert error.details == {
                "retry_after_seconds": 60,
                "reason": "invalid_or_usage_limit",
            }
            assert (
                adapter.quota_after_error(429, operation=UsageOperation.SEARCH, error=error) is None
            )

        # A valid search right after repeated invalid_or_usage 429s must not sleep or trip breaker.
        ok = await adapter.search(
            SearchRequest(project_id="00000000-0000-4000-8000-0000000000aa", query="valid")
        )
        assert ok.provider == "tinyfish"

    assert len(transport.requests) == 3
    assert sleeps == []


def test_next_utc_midnight_at_exact_midnight_returns_following_day() -> None:
    from datetime import timedelta, timezone

    from polyweb.adapters.tinyfish import _next_utc_midnight

    exact_midnight = datetime(2026, 11, 17, 0, 0, 0, tzinfo=UTC)
    assert _next_utc_midnight(exact_midnight) == datetime(2026, 11, 18, 0, 0, 0, tzinfo=UTC)
    assert _next_utc_midnight(datetime(2026, 11, 17, 23, 59, 59, tzinfo=UTC)) == datetime(
        2026, 11, 18, 0, 0, 0, tzinfo=UTC
    )
    # Non-UTC offset: 01:00+02:00 is 23:00 UTC the previous day -> next midnight is 00:00 UTC.
    plus_two = timezone(timedelta(hours=2))
    assert _next_utc_midnight(datetime(2026, 11, 18, 1, 0, 0, tzinfo=plus_two)) == datetime(
        2026, 11, 18, 0, 0, 0, tzinfo=UTC
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("header_date", "expected_relative"),
    [
        ("Thu, 19 Nov 2026 09:53:23 GMT", datetime(2026, 11, 15, 9, 53, 23, tzinfo=UTC)),
        (None, datetime(2026, 11, 20, 12, 0, 0, tzinfo=UTC)),
        ("not-an-http-date", datetime(2026, 11, 20, 12, 0, 0, tzinfo=UTC)),
    ],
)
async def test_search_parses_mixed_date_formats_against_response_time(
    header_date: str | None, expected_relative: datetime
) -> None:
    frozen_clock = datetime(2026, 11, 24, 12, 0, 0, tzinfo=UTC)
    raw_dates = [
        "2023-09-25T15:00:15Z",
        "Wed, 11 Nov 2026 23:13:16 GMT",
        "Oct 18, 2020",
        "4 days ago",
    ]
    items = [
        {"url": f"https://example.com/{i}", "title": f"R{i}", "date": d}
        for i, d in enumerate(raw_dates)
    ]
    headers = {"Date": header_date} if header_date is not None else {}
    transport = _Transport(
        handler=lambda _: httpx.Response(
            200,
            headers=headers,
            json={"query": "mixed", "results": items, "total_results": len(items), "page": 0},
        )
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        adapter = TinyfishAdapter(client, api_key=_VALID_KEY, clock=lambda: frozen_clock)
        response = await adapter.search(
            SearchRequest(project_id="00000000-0000-4000-8000-0000000000aa", query="mixed")
        )

    assert [r.published_at for r in response.results] == [
        datetime(2023, 9, 25, 15, 0, 15, tzinfo=UTC),
        datetime(2026, 11, 11, 23, 13, 16, tzinfo=UTC),
        datetime(2020, 10, 18, 0, 0, tzinfo=UTC),
        expected_relative,
    ]
    assert [r.metadata["date"] for r in response.results] == raw_dates


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("unmatched", "candidates", "expected_message", "expected_details"),
    [
        (
            [".nav", "#missing"],
            ["main", "article", "#content"],
            "fetch failed: no include selector matched (.nav, #missing)",
            {
                "unmatched_selectors": [".nav", "#missing"],
                "candidate_selectors": ["main", "article", "#content"],
            },
        ),
        ([], [], "fetch failed: no include selector matched", {}),
    ],
)
async def test_fetch_selector_not_matched_names_unmatched_selectors_and_preserves_details(
    unmatched: list[str],
    candidates: list[str],
    expected_message: str,
    expected_details: dict[str, object],
) -> None:
    entry: dict[str, object] = {
        "url": "https://example.com/page",
        "error": "selector_not_matched",
        "unmatched_selectors": unmatched,
        "candidate_selectors": candidates,
    }
    adapter = _adapter(
        _Transport(handler=lambda _: httpx.Response(200, json={"results": [], "errors": [entry]}))
    )

    with pytest.raises(ProviderOperationError) as raised:
        await adapter.fetch(_fetch_request("https://example.com/page"))

    error = raised.value.error
    assert (error.code, error.status_code, error.retryable) == ("selector_not_matched", 422, False)
    assert error.message == expected_message
    assert error.details == expected_details


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "vendor_code", "vendor_message", "expected_code"),
    [
        (403, "FORBIDDEN", "highlights is not enabled for this account", "forbidden"),
        (
            422,
            "INVALID_INPUT",
            "body.include_selectors: Value error, include_selectors contains an unsupported CSS "
            "selector ('{bad'): Invalid character '{' position 0",
            "bad_request",
        ),
        (400, "INVALID_INPUT", 'Field "after_date": after_date must be YYYY-MM-DD', "bad_request"),
    ],
)
async def test_http_400_403_422_keep_provider_message_and_scrub_key(
    status: int, vendor_code: str, vendor_message: str, expected_code: str
) -> None:
    key_text = _VALID_KEY.get_secret_value()
    transport = _Transport(
        handler=lambda _: httpx.Response(
            status,
            json={"error": {"code": vendor_code, "message": f"{vendor_message} ({key_text})"}},
        )
    )
    adapter = _adapter(transport)

    with pytest.raises(ProviderOperationError) as raised:
        await adapter.fetch(_fetch_request("https://example.com/page"))

    error = raised.value.error
    assert (error.code, error.status_code, error.retryable) == (expected_code, status, False)
    assert error.details.get("invalid_request") is (True if status in (400, 422) else None)
    assert vendor_message in error.message
    assert key_text not in error.message
    assert key_text not in str(raised.value)


@pytest.mark.asyncio
async def test_http_400_scrubs_api_key_before_500_char_truncation() -> None:
    key_text = _VALID_KEY.get_secret_value()
    # Place the API key straddling the 500-char boundary so truncating first would leak a prefix.
    raw_message = f"{'x' * 485}{key_text}{'y' * 50}"
    transport = _Transport(
        handler=lambda _: httpx.Response(
            400,
            json={"error": {"code": "INVALID_INPUT", "message": raw_message}},
        )
    )
    adapter = _adapter(transport)

    with pytest.raises(ProviderOperationError) as raised:
        await adapter.fetch(_fetch_request("https://example.com/page"))

    error = raised.value.error
    assert (error.code, error.status_code, error.retryable) == ("bad_request", 400, False)
    assert len(error.message) == 500
    assert error.message.endswith("...")
    assert "[REDACTED]" in error.message
    assert key_text[:12] not in error.message
    assert key_text not in str(raised.value)
