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
            raise self._error(
                "configuration_error",
                "no Serper API key configured",
                retryable=False,
            )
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
        response = await self._client.send(wire_request, auth=None, follow_redirects=False)
        if response.status_code >= 500 and response.status_code not in RETRYABLE_STATUS_CODES:
            raise self._http_error(response)
        return response

    async def search(self, request: SearchRequest) -> SearchResponse:
        options = request.provider_options.serper if request.provider_options is not None else None
        search_type: SerperSearchType = options.search_type if options is not None else "search"
        endpoint, payload = build_serper_search_payload(request, options)
        try:
            response = await self._runner.run(self.name, lambda: self._post(endpoint, payload))
        except ProviderOperationError as exc:
            raise self._remap_error(exc) from None

        try:
            if response.is_error:
                raise self._http_error(response) from None
            body = response.json()
            if not isinstance(body, dict):
                raise self._error("invalid_response", "malformed search response")
            results, provider_metadata, credits_used = normalize_serper_search_response(
                body,
                search_type=search_type,
                query=request.query,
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
        try:
            response = await self._runner.run(
                self.name, lambda: self._post(SERPER_SCRAPE_URL, payload)
            )
        except ProviderOperationError as exc:
            raise self._remap_error(exc) from None

        try:
            if response.is_error:
                raise self._http_error(response) from None
            body = response.json()
            if not isinstance(body, dict) or ("markdown" not in body and "text" not in body):
                raise self._error("invalid_response", "malformed fetch response")
            content, title, metadata, credits_used = normalize_serper_scrape_response(
                body,
                requested_url=str(request.url),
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
        except ProviderOperationError:
            raise
        except Exception:
            raise self._error("invalid_response", "malformed fetch response") from None

    async def estimate_cost(self, request: SearchRequest | FetchRequest) -> CostEstimate:
        if isinstance(request, SearchRequest):
            options = (
                request.provider_options.serper if request.provider_options is not None else None
            )
            search_type: SerperSearchType = options.search_type if options is not None else "search"
            credits = estimate_serper_search_credits(request.limit, search_type)
            return CostEstimate(
                provider=self.name,
                operation=UsageOperation.SEARCH,
                units=Decimal(credits),
                currency="CREDIT",
                notes="Serper.dev search credit estimate",
            )
        return CostEstimate(
            provider=self.name,
            operation=UsageOperation.FETCH,
            units=Decimal(SERPER_SCRAPE_MAX_RESERVATION_CREDITS),
            currency="CREDIT",
            notes="Serper.dev scrape max reservation; settled to response credits",
        )

    def _usage_event(
        self,
        operation: UsageOperation,
        credits_used: int | None,
        *,
        fallback: int | None = None,
    ) -> UsageEvent | None:
        if credits_used is not None:
            return UsageEvent(
                provider=self.name,
                operation=operation,
                units=Decimal(credits_used),
                unit_kind=UnitKind.CREDIT,
                display_unit="credits",
                observed_at=datetime.now(UTC),
            )
        if fallback is not None:
            return UsageEvent(
                provider=self.name,
                operation=operation,
                units=Decimal(fallback),
                unit_kind=UnitKind.CREDIT,
                display_unit="credits",
                observed_at=datetime.now(UTC),
                metadata={"estimated": True},
            )
        return None

    def _http_error(self, response: httpx.Response) -> ProviderOperationError:
        status = response.status_code
        if status in (401, 403):
            return self._error("invalid_api_key", "invalid API key", retryable=False, status=status)
        if status == 402:
            return self._error(
                "quota_exhausted", "insufficient credits", retryable=False, status=402
            )
        if status == 429:
            return self._error("rate_limited", "rate limit exceeded", retryable=True, status=429)
        return self._error(
            "http_error",
            f"HTTP {status}",
            retryable=status >= 500 or status in RETRYABLE_STATUS_CODES,
            status=status,
        )

    def _remap_error(self, exc: ProviderOperationError) -> ProviderOperationError:
        if exc.error.status_code == 429 and exc.error.code == "http_error":
            return self._error("rate_limited", "rate limit exceeded", retryable=True, status=429)
        return exc

    def _error(
        self,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        status: int | None = None,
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
