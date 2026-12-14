"""Serper.dev provider adapter: Google SERP search verticals and URL scrape over HTTPX.

Wraps the caller-owned shared HTTPX client in the shared :class:`ResilientRunner`,
enforcing fail-closed authentication via the ``X-API-KEY`` header. Search calls
target ``POST https://google.serper.dev/{search_type}`` across all nine supported
verticals, and fetch calls target ``POST https://scrape.serper.dev``.
"""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx
from pydantic import SecretStr

from polyweb.adapters._serper_support import (
    SERPER_SCRAPE_MAX_RESERVATION_CREDITS,
    SERPER_SCRAPE_URL,
    build_serper_scrape_payload,
    build_serper_search_payload,
    estimate_serper_search_credits,
    normalize_serper_scrape_response,
    normalize_serper_search_response,
)
from polyweb.adapters.base import ProviderAdapter
from polyweb.infrastructure.resilience import (
    RETRYABLE_STATUS_CODES,
    ProviderOperationError,
    ResilientRunner,
)
from polyweb.models.contracts import (
    CostEstimate,
    FetchedDocument,
    FetchRequest,
    FetchResponse,
    ProviderCapabilities,
    ProviderError,
    SearchRequest,
    SearchResponse,
    UnitKind,
    UsageEvent,
    UsageOperation,
)
from polyweb.models.provider_names import ProviderName
from polyweb.models.provider_options import SerperSearchType

__all__ = ["SerperAdapter"]

_API_KEY_HEADER = "X-API-KEY"
_HTTP_ERRORS: dict[int, tuple[str, str, bool]] = {
    401: ("invalid_api_key", "invalid API key", False),
    402: ("quota_exhausted", "insufficient credits", False),
    403: ("invalid_api_key", "invalid API key", False),
    429: ("rate_limited", "rate limit exceeded", True),
}


class SerperAdapter(ProviderAdapter):
    """Search and URL-scrape adapter for the Serper.dev API."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        runner: ResilientRunner | None = None,
        api_key: SecretStr | None = None,
    ) -> None:
        if api_key is None or not api_key.get_secret_value().strip():
            raise self._error("configuration_error", "no Serper API key configured")
        self._client = client
        self._runner = runner or ResilientRunner(client)
        self._api_key = api_key

    @property
    def name(self) -> str:
        return ProviderName.SERPER.value

    _CAPABILITIES = ProviderCapabilities(search=True, fetch=True, cost_estimate=True, quota=False)

    @property
    def capabilities(self) -> ProviderCapabilities:
        return self._CAPABILITIES

    def _headers(self) -> dict[str, str]:
        headers: dict[str, str] = {
            _API_KEY_HEADER: self._api_key.get_secret_value(),
            "Content-Type": "application/json",
        }
        user_agent = self._client.headers.get("User-Agent")
        if isinstance(user_agent, str):
            headers["User-Agent"] = user_agent
        return headers

    async def _post(self, url: str, payload: dict[str, Any]) -> httpx.Response:
        wire_request = httpx.Request("POST", url, json=payload, headers=self._headers())
        response = await self._traced_http(
            "POST", url, lambda: self._client.send(wire_request, auth=None, follow_redirects=False)
        )
        if response.is_error and response.status_code not in RETRYABLE_STATUS_CODES:
            raise self._http_error(response)
        return response

    async def _run_post(self, url: str, payload: dict[str, Any], *, kind: str) -> dict[str, Any]:
        try:
            response = await self._runner.run(self.name, lambda: self._post(url, payload))
        except ProviderOperationError as exc:
            raise self._remap_error(exc) from None
        try:
            body = response.json()
        except Exception:
            raise self._error("invalid_response", f"malformed {kind} response") from None
        if not isinstance(body, dict):
            raise self._error("invalid_response", f"malformed {kind} response")
        return body

    async def search(self, request: SearchRequest) -> SearchResponse:
        options = request.provider_options.serper if request.provider_options is not None else None
        search_type: SerperSearchType = options.search_type if options is not None else "search"
        endpoint, payload = build_serper_search_payload(request, options)
        body = await self._run_post(endpoint, payload, kind="search")
        try:
            results, provider_metadata, credits_used = normalize_serper_search_response(
                body, search_type=search_type, query=request.query
            )
            results = results[: request.limit]
            usage = self._usage_event(
                UsageOperation.SEARCH,
                credits_used,
                fallback=estimate_serper_search_credits(request.limit, search_type),
            )
            return SearchResponse(
                query=request.query,
                provider=self.name,
                results=results,
                total_results=len(results),
                usage=usage,
                provider_metadata=provider_metadata,
            )
        except ProviderOperationError:
            raise
        except Exception:
            raise self._error("invalid_response", "malformed search response") from None

    async def fetch(self, request: FetchRequest) -> FetchResponse:
        options = request.provider_options.serper if request.provider_options is not None else None
        payload = build_serper_scrape_payload(request, options)
        body = await self._run_post(SERPER_SCRAPE_URL, payload, kind="fetch")
        try:
            return self._build_fetch_response(request, body)
        except ProviderOperationError:
            raise
        except Exception:
            raise self._error("invalid_response", "malformed fetch response") from None

    def _build_fetch_response(self, request: FetchRequest, body: dict[str, Any]) -> FetchResponse:
        if "markdown" not in body and "text" not in body:
            raise self._error("invalid_response", "malformed fetch response")
        content, title, metadata, credits_used = normalize_serper_scrape_response(
            body, requested_url=str(request.url)
        )
        if request.max_chars is not None and len(content) > request.max_chars:
            content = content[: max(0, request.max_chars)]
            metadata["truncated"] = True
        has_markdown = isinstance(body.get("markdown"), str) and bool(body["markdown"].strip())
        return FetchResponse(
            provider=self.name,
            document=FetchedDocument(
                url=request.url,
                content=content,
                title=title,
                content_type="text/markdown" if has_markdown else "text/plain",
                fetched_at=datetime.now(UTC),
                metadata=metadata,
            ),
            usage=self._usage_event(UsageOperation.FETCH, credits_used),
        )

    async def estimate_cost(self, request: SearchRequest | FetchRequest) -> CostEstimate:
        if isinstance(request, SearchRequest):
            options = request.provider_options.serper if request.provider_options else None
            search_type: SerperSearchType = options.search_type if options else "search"
            credits = estimate_serper_search_credits(request.limit, search_type)
            op, notes = UsageOperation.SEARCH, "Serper.dev search credit estimate"
        else:
            credits = SERPER_SCRAPE_MAX_RESERVATION_CREDITS
            op = UsageOperation.FETCH
            notes = "Serper.dev scrape max reservation; settled to response credits"
        return CostEstimate(
            provider=self.name,
            operation=op,
            units=Decimal(credits),
            currency="CREDIT",
            notes=notes,
        )

    def _usage_event(
        self, operation: UsageOperation, credits_used: int | None, *, fallback: int | None = None
    ) -> UsageEvent | None:
        units = credits_used if credits_used is not None else fallback
        if units is None:
            return None
        return UsageEvent(
            provider=self.name,
            operation=operation,
            units=Decimal(units),
            unit_kind=UnitKind.CREDIT,
            display_unit="credits",
            observed_at=datetime.now(UTC),
            metadata={"estimated": True} if credits_used is None else {},
        )

    def _http_error(self, response: httpx.Response) -> ProviderOperationError:
        status = response.status_code
        code, message, retryable = _HTTP_ERRORS.get(
            status, ("http_error", f"HTTP {status}", status in RETRYABLE_STATUS_CODES)
        )
        return self._error(code, message, retryable=retryable, status=status)

    def _remap_error(self, exc: ProviderOperationError) -> ProviderOperationError:
        if exc.error.status_code == 429 and exc.error.code == "http_error":
            return self._error("rate_limited", "rate limit exceeded", retryable=True, status=429)
        return exc

    def _error(
        self, code: str, message: str, *, retryable: bool = False, status: int | None = None
    ) -> ProviderOperationError:
        return ProviderOperationError(
            ProviderError(
                provider=self.name,
                code=code,
                message=message,
                retryable=retryable,
                status_code=status,
            )
        )
