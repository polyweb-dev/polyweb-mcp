"""Tavily 429 retry delays: ``Retry-After`` header, keyless body envelope, SDK error.

Every test drives a real search through the installed ``AsyncTavilyClient``
on an ``httpx.MockTransport`` (or the injected-SDK seam where no response is
observed) and asserts the normalized ``rate_limited`` error the caller sees.
Mock bodies are served as unread streams, the way a real network response
reaches the adapter's response hook.
"""

import json
from collections.abc import AsyncIterator

import httpx
import pytest
from pydantic import SecretStr
from tavily.errors import TavilyKeylessLimitError

from polyweb.adapters.tavily import TavilyAdapter
from polyweb.infrastructure.resilience import ProviderOperationError, ResilientRunner
from polyweb.models.contracts import SearchRequest
from polyweb.models.provider_limits import AuthMode

_REQUEST = SearchRequest(project_id="00000000-0000-4000-8000-0000000000aa", query="slow")


class _UnreadStream(httpx.AsyncByteStream):
    """A response body that is only available by reading the stream."""

    def __init__(self, body: bytes) -> None:
        self._body = body

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self._body


def _envelope(**error: object) -> bytes:
    return json.dumps({"error": {"code": "rate_limited", "message": "slow", **error}}).encode()


async def _rate_limited_details(
    body: bytes,
    *,
    headers: dict[str, str] | None = None,
    auth: AuthMode = AuthMode.KEYED,
) -> dict[str, object]:
    """Serve one 429 to a real-SDK search and return the normalized error details."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            headers={"content-type": "application/json", **(headers or {})},
            stream=_UnreadStream(body),
        )

    caller = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    api_key = SecretStr("tvly-retry-after") if auth is AuthMode.KEYED else None
    adapter = TavilyAdapter(caller, runner=ResilientRunner(caller, max_attempts=1), api_key=api_key)
    try:
        with pytest.raises(ProviderOperationError) as excinfo:
            await adapter.search(_REQUEST)
    finally:
        await adapter.aclose()
        await caller.aclose()
    error = excinfo.value.error
    assert (error.code, error.status_code, error.retryable) == ("rate_limited", 429, True)
    assert error.message == "usage limit exceeded"
    return error.details


@pytest.mark.parametrize("auth", [AuthMode.KEYED, AuthMode.KEYLESS])
@pytest.mark.parametrize(
    ("value", "expected"),
    [(0, 0), (7, 7), (2.5, 3), (0.1, 1)],
)
async def test_envelope_delay_reaches_the_rate_limited_error(
    auth: AuthMode, value: float, expected: int
) -> None:
    details = await _rate_limited_details(_envelope(retry_after_seconds=value), auth=auth)

    assert details == {"retry_after_seconds": expected}


@pytest.mark.parametrize(
    "body",
    [
        _envelope(retry_after_seconds=True),
        _envelope(retry_after_seconds=-1),
        _envelope(retry_after_seconds="5"),
        _envelope(retry_after_seconds=None),
        _envelope(),
        b'{"error": {"retry_after_seconds": NaN}}',
        b'{"error": {"retry_after_seconds": Infinity}}',
        b'{"error": "slow down"}',
        b'{"detail": "slow down"}',
        b'[{"error": {"retry_after_seconds": 5}}]',
        b"not json",
    ],
    ids=[
        "bool",
        "negative",
        "string",
        "null",
        "missing",
        "nan",
        "infinity",
        "error-not-object",
        "no-error",
        "list-body",
        "invalid-json",
    ],
)
async def test_unusable_envelope_delay_is_omitted(body: bytes) -> None:
    assert await _rate_limited_details(body) == {}


async def test_retry_after_header_wins_over_envelope() -> None:
    details = await _rate_limited_details(
        _envelope(retry_after_seconds=30), headers={"Retry-After": "7"}
    )

    assert details == {"retry_after_seconds": 7}


async def test_keyless_header_wins_over_sdk_error_delay() -> None:
    details = await _rate_limited_details(
        _envelope(retry_after_seconds=30), headers={"Retry-After": "7"}, auth=AuthMode.KEYLESS
    )

    assert details == {"retry_after_seconds": 7}


class _KeylessLimitSDK:
    """Injected SDK seam: raises the keyless limit error without any response."""

    def __init__(self, retry_after_seconds: object) -> None:
        self._error = TavilyKeylessLimitError(
            "slow",
            code="rate_limited",
            retry_after_seconds=retry_after_seconds,
        )

    async def search(self, **kwargs: object) -> object:
        raise self._error


async def _sdk_error_details(retry_after_seconds: object) -> dict[str, object]:
    adapter = TavilyAdapter(
        httpx.AsyncClient(),
        runner=ResilientRunner(httpx.AsyncClient(), max_attempts=1),
        sdk_client=_KeylessLimitSDK(retry_after_seconds),
    )
    with pytest.raises(ProviderOperationError) as excinfo:
        await adapter.search(_REQUEST)
    error = excinfo.value.error
    assert (error.code, error.status_code, error.retryable) == ("rate_limited", 429, True)
    return error.details


@pytest.mark.parametrize(("value", "expected"), [(0, 0), (4, 4), (2.5, 3)])
async def test_sdk_error_delay_is_used_without_an_observed_response(
    value: float, expected: int
) -> None:
    assert await _sdk_error_details(value) == {"retry_after_seconds": expected}


@pytest.mark.parametrize("value", [None, True, -1, "4", float("nan")])
async def test_unusable_sdk_error_delay_is_omitted(value: object) -> None:
    assert await _sdk_error_details(value) == {}
