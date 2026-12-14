"""Tinyfish provider adapter: search and fetch over HTTPX.

Wraps the caller-owned shared HTTPX client in the shared ResilientRunner,
enforcing fail-closed authentication (X-API-Key). Executes search queries via
GET https://api.search.tinyfish.ai and markdown document extraction via
POST https://api.fetch.tinyfish.ai.
"""

import json
import math
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, NoReturn, cast

import httpx
from pydantic import SecretStr, ValidationError

from polyweb.adapters.base import ProviderAdapter, parse_error_record
from polyweb.infrastructure.dates import (
    parse_http_date,
    parse_iso_datetime,
    parse_published_datetime,
)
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
    HealthStatus,
    ProviderCapabilities,
    ProviderError,
    ProviderHealth,
    QuotaSnapshot,
    QuotaSource,
    SearchRequest,
    SearchResponse,
    SearchResult,
    UnitKind,
    UsageEvent,
    UsageOperation,
)
from polyweb.models.provider_limits import NativeUsageSnapshot, UsageSyncRequest
from polyweb.models.provider_options import TinyfishSearchOptions

__all__ = ["TinyfishAdapter"]

_NAME = "tinyfish"
_SEARCH_URL = "https://api.search.tinyfish.ai"
_FETCH_URL = "https://api.fetch.tinyfish.ai"
_API_KEY_HEADER = "X-API-Key"
_MAX_PROVIDER_ERROR_MESSAGE_CHARS = 500


class TinyfishAdapter(ProviderAdapter):
    """Search, fetch, and cost-estimate operations against the Tinyfish API."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        runner: ResilientRunner | None = None,
        api_key: SecretStr | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if api_key is None or not api_key.get_secret_value().strip():
            raise self._error(
                "configuration_error",
                "no Tinyfish API key configured",
                retryable=False,
            )
        self._client = client
        self._runner = runner or ResilientRunner(client)
        self._api_key = api_key
        self._clock = clock or (lambda: datetime.now(UTC))
        self._last_free_allowance_reset_at: datetime | None = None

    @property
    def name(self) -> str:
        return _NAME

    _CAPABILITIES = ProviderCapabilities(search=True, fetch=True, cost_estimate=True, quota=False)

    @property
    def capabilities(self) -> ProviderCapabilities:
        return self._CAPABILITIES

    def _auth(self) -> dict[str, str]:
        if self._api_key is None or not self._api_key.get_secret_value().strip():
            raise self._error(
                "configuration_error",
                "no Tinyfish API key configured",
                retryable=False,
            )
        return {_API_KEY_HEADER: self._api_key.get_secret_value()}

    async def _send_request(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> httpx.Response:
        # Forward only the shared client user-agent, never its credentials or cookies.
        user_agent = self._client.headers.get("User-Agent")
        if user_agent is not None:
            headers["User-Agent"] = user_agent
        request = httpx.Request(method, url, json=json, params=params, headers=headers)
        response = await self._traced_http(
            method, url, lambda: self._client.send(request, auth=None, follow_redirects=False)
        )
        # Surface 429s and non-retryable HTTP errors before ResilientRunner
        # consumes the response: 429s preserve Retry-After and details.reason
        # (keeping free_allowance_exhausted and invalid_or_usage_limit
        # non-retryable), while non-retryable 4xx/5xx report error=exc cleanly
        # to _CapacityCharger without losing failure accounting.
        if response.status_code == 429 or (
            response.is_error and response.status_code not in RETRYABLE_STATUS_CODES
        ):
            raise self._http_error(response)
        return response

    async def search(self, request: SearchRequest) -> SearchResponse:
        try:
            response = await self._runner.run(self.name, lambda: self._search_request(request))
        except ProviderOperationError as exc:
            raise self._remap_error(exc) from None

        try:
            if response.is_error:
                raise self._http_error(response) from None
            self._last_free_allowance_reset_at = None
            payload = response.json()
            if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
                raise self._error("invalid_response", "malformed search response")
            response_time = _response_time(response, self._clock)
            results, parse_errors = self._normalize_results(
                payload["results"], reference_time=response_time
            )
            results = results[: request.limit]
            total_results = payload.get("total_results")
            if not isinstance(total_results, int) or total_results < 0:
                total_results = len(results)
            usage = self._usage_event(UsageOperation.SEARCH)
            if parse_errors:
                usage.metadata["parse_errors"] = parse_errors
            return SearchResponse(
                query=request.query,
                provider=self.name,
                results=results,
                total_results=total_results,
                usage=usage,
            )
        except ProviderOperationError:
            raise
        except Exception:
            raise self._error("invalid_response", "malformed search response") from None

    def _normalize_results(
        self, items: list[Any], *, reference_time: datetime
    ) -> tuple[list[SearchResult], list[dict[str, object]]]:
        """Normalize raw search items, recording per-item parse failures."""
        results: list[SearchResult] = []
        parse_errors: list[dict[str, object]] = []
        for index, item in enumerate(items):
            try:
                results.append(self._normalize_result(item, reference_time=reference_time))
            except ValidationError:
                parse_errors.append(parse_error_record(index))
            except ProviderOperationError as exc:
                if exc.error.code != "invalid_response":
                    raise
                parse_errors.append(parse_error_record(index))
        return results, parse_errors

    def _search_params(self, request: SearchRequest) -> dict[str, str | int]:
        options = (
            request.provider_options.tinyfish if request.provider_options is not None else None
        )
        params: dict[str, str | int] = {
            "query": request.query,
            "page": options.page if options is not None and options.page is not None else 0,
        }
        params.update(_search_domain_params(request, options))
        params.update(_search_locale_params(request, options))
        if options is not None:
            for key in _SEARCH_SCALAR_OPTIONS:
                value = getattr(options, key)
                if value is not None:
                    params[key] = value
        return params

    async def _search_request(self, request: SearchRequest) -> httpx.Response:
        return await self._send_request(
            "GET",
            _SEARCH_URL,
            self._auth(),
            params=self._search_params(request),
        )

    def _normalize_result(self, item: Any, *, reference_time: datetime) -> SearchResult:
        if not isinstance(item, dict):
            raise self._error("invalid_response", "malformed search result item")
        url = item.get("url")
        if not isinstance(url, str) or not url:
            raise self._error("invalid_response", "missing or invalid url in search result")
        metadata: dict[str, Any] = {}
        for key in (
            "site_name",
            "position",
            "date",
            "publisher",
            "authors",
            "venue",
            "year",
            "cited_by_count",
            "pdf_url",
        ):
            if item.get(key) is not None:
                metadata[key] = item[key]
        published_raw = item.get("date") or item.get("published_date") or item.get("published_at")
        published_at = (
            parse_published_datetime(published_raw, reference=reference_time)
            if published_raw
            else None
        )
        return SearchResult(
            title=item.get("title") or "",
            url=cast(Any, url),
            snippet=item.get("snippet") or item.get("description") or "",
            published_at=published_at,
            metadata=metadata,
        )

    def _handle_fetch_errors(self, errors: Any) -> NoReturn:
        if isinstance(errors, list) and errors:
            first_err = errors[0] if isinstance(errors[0], dict) else {}
            err_type = str(first_err.get("error", ""))
            if err_type == "selector_not_matched":
                raise self._selector_not_matched_error(first_err)
            if err_type == "invalid_url":
                raise self._error(
                    "bad_request",
                    "fetch failed: invalid URL",
                    retryable=False,
                    status=400,
                )
            status_raw = first_err.get("status")
            fallback_status = 502 if err_type in ("target_unreachable", "proxy_error") else 404
            parsed_status = (
                int(status_raw)
                if status_raw is not None and str(status_raw).isdigit()
                else fallback_status
            )
            status_code = (
                403
                if parsed_status == 999 or err_type == "bot_blocked"
                else min(599, max(100, parsed_status))
            )
            if err_type == "timeout":
                raise self._error("timeout", "fetch timed out", retryable=True, status=504)
            if err_type == "bot_blocked":
                raise self._error(
                    "bot_blocked",
                    "fetch failed: target site blocked automated bot access",
                    retryable=False,
                    status=403,
                )
            if err_type in ("login_required", "auth_required"):
                raise self._error(
                    "bot_blocked",
                    "fetch failed: target site requires authentication or login",
                    retryable=False,
                    status=403,
                )
            if err_type == "empty_content":
                raise self._error(
                    "fetch_failed",
                    "fetch failed: target page returned empty content",
                    retryable=False,
                    status=status_code,
                )
            if err_type in ("target_unreachable", "proxy_error"):
                raise self._error(
                    "transport_error",
                    "fetch failed: target page unavailable",
                    retryable=True,
                    status=status_code,
                )
            if err_type == "target_http_error" or status_code in RETRYABLE_STATUS_CODES:
                raise self._error(
                    "http_error",
                    f"fetch failed: target returned HTTP {status_code}",
                    retryable=status_code in RETRYABLE_STATUS_CODES,
                    status=status_code,
                )
            raise self._error(
                "not_found",
                "fetch failed: target page not found",
                retryable=False,
                status=status_code,
            )
        raise self._error("invalid_response", "no extraction results returned")

    def _selector_not_matched_error(self, entry: dict[str, Any]) -> ProviderOperationError:
        unmatched = self._selector_list(entry.get("unmatched_selectors"))
        candidates = self._selector_list(entry.get("candidate_selectors"))
        message = (
            f"fetch failed: no include selector matched ({', '.join(unmatched)})"
            if unmatched
            else "fetch failed: no include selector matched"
        )
        details: dict[str, Any] = {}
        if unmatched:
            details["unmatched_selectors"] = unmatched
        if candidates:
            details["candidate_selectors"] = candidates
        return self._error(
            "selector_not_matched",
            message,
            retryable=False,
            status=422,
            details=details,
        )

    def _selector_list(self, value: Any) -> list[str]:
        if not isinstance(value, list):
            return []
        return [
            self._scrub_api_key(item.strip())
            for item in value
            if isinstance(item, str) and item.strip()
        ]

    def _parse_fetch_document(self, item: Any, request: FetchRequest) -> FetchedDocument:
        if not isinstance(item, dict):
            raise self._error("invalid_response", "malformed fetch document item")
        raw_content = item.get("text") if item.get("text") is not None else item.get("content")
        content = _fetch_content(raw_content, item)
        if content is None:
            raise self._error("invalid_response", "missing or non-string text in fetch response")

        truncated = False
        if request.max_chars is not None and len(content) > request.max_chars:
            content = content[: max(0, request.max_chars)]
            truncated = True

        title = item.get("title") if isinstance(item.get("title"), str) else None
        metadata: dict[str, Any] = {"truncated": True} if truncated else {}
        metadata.update(
            {key: item[key] for key in _FETCH_METADATA_KEYS if item.get(key) is not None}
        )
        content_type = _fetch_content_type(item.get("format"), raw_content)

        return FetchedDocument(
            url=request.url,
            content=content,
            title=title,
            content_type=content_type,
            fetched_at=datetime.now(UTC),
            metadata=metadata,
        )

    async def fetch(self, request: FetchRequest) -> FetchResponse:
        try:
            response = await self._runner.run(self.name, lambda: self._fetch_request(request))
        except ProviderOperationError as exc:
            raise self._remap_error(exc) from None

        try:
            if response.is_error:
                raise self._http_error(response) from None
            self._last_free_allowance_reset_at = None
            payload = response.json()
            if not isinstance(payload, dict):
                raise self._error("invalid_response", "malformed fetch response")
            results = payload.get("results")
            if not isinstance(results, list) or len(results) == 0:
                self._handle_fetch_errors(payload.get("errors"))

            document = self._parse_fetch_document(results[0], request)
            return FetchResponse(
                provider=self.name,
                document=document,
                usage=self._usage_event(UsageOperation.FETCH),
            )
        except ProviderOperationError:
            raise
        except Exception:
            raise self._error("invalid_response", "malformed fetch response") from None

    async def _fetch_request(self, request: FetchRequest) -> httpx.Response:
        headers = self._auth()
        headers["Content-Type"] = "application/json"
        options = (
            request.provider_options.tinyfish if request.provider_options is not None else None
        )
        payload: dict[str, Any] = {
            "urls": [str(request.url)],
            "format": options.format
            if options is not None and options.format is not None
            else "markdown",
        }
        if options is not None:
            for key in (
                "purpose",
                "links",
                "image_links",
                "iframe_links",
                "ttl",
                "per_url_timeout_ms",
                "if_none_match",
                "if_modified_since",
                "include_etag_and_last_modified",
            ):
                value = getattr(options, key)
                if value is not None:
                    payload[key] = value
            for key in ("include_selectors", "exclude_selectors"):
                value = getattr(options, key)
                if value is not None:
                    payload[key] = list(value)
            if options.highlights is not None:
                payload["highlights"] = options.highlights.model_dump(exclude_none=True)
        return await self._send_request(
            "POST",
            _FETCH_URL,
            headers,
            json=payload,
        )

    async def estimate_cost(self, request: SearchRequest | FetchRequest) -> CostEstimate:
        operation = (
            UsageOperation.SEARCH if isinstance(request, SearchRequest) else UsageOperation.FETCH
        )
        return CostEstimate(
            provider=self.name,
            operation=operation,
            units=Decimal("0"),
            currency="USD",
            notes="free tier",
        )

    def _usage_event(self, operation: UsageOperation) -> UsageEvent:
        return UsageEvent(
            provider=self.name,
            operation=operation,
            units=Decimal("1"),
            unit_kind=UnitKind.REQUEST,
            display_unit="requests",
            observed_at=datetime.now(UTC),
            metadata={"cost_usd": Decimal("0")},
        )

    async def usage_snapshot(self, request: UsageSyncRequest) -> NativeUsageSnapshot | None:
        """Return no native observation: search and fetch have no wallet.

        Tinyfish search and fetch draw no wallet budget. The adapter ignores
        its Agent and Browser wallet endpoints for these operations. Its rate
        counters are not funds, so no snapshot exists.
        """

        return None

    async def health(self) -> ProviderHealth:
        return ProviderHealth(
            provider=self.name,
            status=HealthStatus.UNKNOWN,
            checked_at=datetime.now(UTC),
        )

    async def aclose(self) -> None:
        pass

    def quota_after_error(
        self,
        status: int | None,
        *,
        operation: UsageOperation | None = None,
        error: ProviderError | None = None,
    ) -> QuotaSnapshot | None:
        """Record observed daily-allowance exhaustion resetting at next 00:00 UTC."""
        if status != 429:
            return None
        if error is not None:
            if error.code != "quota_exhausted":
                return None
            reset_at = parse_iso_datetime(error.details.get("reset_at")) or _next_utc_midnight(
                self._clock()
            )
        else:
            reset_at = self._last_free_allowance_reset_at
            if reset_at is None:
                return None
        self._last_free_allowance_reset_at = None
        now = self._clock()
        is_fetch = operation is UsageOperation.FETCH
        return QuotaSnapshot(
            provider=self.name,
            source=QuotaSource.OBSERVED,
            remaining=Decimal("0"),
            limit=Decimal("1000") if is_fetch else Decimal("12000"),
            reset_at=reset_at,
            observed_at=now,
            unit_kind=UnitKind.REQUEST,
            display_unit="urls" if is_fetch else "requests",
            metadata={
                "window": "daily",
                "exhaustion": True,
                "exhaustion_status": 429,
                "reason": "free_allowance_exhausted",
            },
        )

    def _http_error(self, response: httpx.Response) -> ProviderOperationError:
        status = response.status_code
        if status == 401:
            return self._error("invalid_api_key", "invalid API key", retryable=False, status=401)
        if status == 402:
            return self._error(
                "quota_exhausted", "insufficient credits", retryable=False, status=402
            )
        if status == 403:
            message = self._provider_error_message(response) or "HTTP 403"
            return self._error("forbidden", message, retryable=False, status=403)
        if status in (400, 422):
            message = self._provider_error_message(response) or f"HTTP {status}"
            return self._error(
                "bad_request",
                message,
                retryable=False,
                status=status,
                details={"invalid_request": True},
            )
        if status == 429:
            reason = _rate_limit_reason(response)
            if reason == "free_allowance_exhausted":
                reset_at = _next_utc_midnight(self._clock())
                self._last_free_allowance_reset_at = reset_at
                return self._error(
                    "quota_exhausted",
                    "daily free allowance exhausted",
                    retryable=False,
                    status=429,
                    details={
                        "reason": "free_allowance_exhausted",
                        "reset_at": reset_at.isoformat(),
                    },
                )
            self._last_free_allowance_reset_at = None
            details: dict[str, Any] = {}
            retry_after = _retry_after_seconds(response, self._clock)
            if retry_after is not None:
                details["retry_after_seconds"] = retry_after
            if reason is not None:
                details["reason"] = reason
            return self._error(
                "rate_limited",
                "rate limit exceeded",
                retryable=reason != "invalid_or_usage_limit",
                status=429,
                details=details,
            )
        return self._error(
            "http_error",
            f"HTTP {status}",
            retryable=status in RETRYABLE_STATUS_CODES,
            status=status,
        )

    def _provider_error_message(self, response: httpx.Response) -> str | None:
        """Extract the sanitized vendor message from a Tinyfish error envelope."""
        try:
            payload: Any = response.json()
        except Exception:
            return None
        if not isinstance(payload, dict):
            return None
        error = payload.get("error")
        raw = error.get("message") if isinstance(error, dict) else None
        if not isinstance(raw, str):
            return None
        message = self._scrub_api_key(raw.strip())
        if not message:
            return None
        if len(message) > _MAX_PROVIDER_ERROR_MESSAGE_CHARS:
            return f"{message[: _MAX_PROVIDER_ERROR_MESSAGE_CHARS - 3]}..."
        return message

    def _scrub_api_key(self, text: str) -> str:
        secret = self._api_key.get_secret_value() if self._api_key is not None else ""
        if secret and secret in text:
            return text.replace(secret, "[REDACTED]")
        return text

    def _remap_error(self, exc: ProviderOperationError) -> ProviderOperationError:
        if exc.error.status_code == 429 and exc.error.code == "http_error":
            self._last_free_allowance_reset_at = None
            return self._error("rate_limited", "rate limit exceeded", retryable=True, status=429)
        return exc

    def _error(
        self,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        status: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> ProviderOperationError:
        return ProviderOperationError(
            ProviderError(
                provider=self.name,
                code=code,
                message=message,
                retryable=retryable,
                status_code=status,
                details=details or {},
            )
        )


_SEARCH_SCALAR_OPTIONS = (
    "purpose",
    "recency_minutes",
    "after_date",
    "before_date",
    "domain_type",
    "pub_year_min",
    "pub_year_max",
)

_FETCH_METADATA_KEYS = (
    "final_url",
    "description",
    "language",
    "author",
    "published_date",
    "latency_ms",
    "format",
    "links",
    "image_links",
    "iframe_links",
    "not_modified",
    "etag",
    "last_modified",
    "unmatched_selectors",
    "highlights",
)

_FETCH_CONTENT_TYPES = {
    "html": "text/html",
    "json": "application/json",
    "plain": "text/plain",
    "text": "text/plain",
}


def _search_domain_params(
    request: SearchRequest, options: TinyfishSearchOptions | None
) -> dict[str, str]:
    """Include/exclude domain filters; explicit options override ``-domain`` syntax."""
    include = [domain for domain in request.domains if not domain.startswith("-")]
    exclude = [domain.lstrip("-") for domain in request.domains if domain.startswith("-")]
    if options is not None and options.include_domains is not None:
        include = list(options.include_domains)
    if options is not None and options.exclude_domains is not None:
        exclude = list(options.exclude_domains)
    filters = {"include_domains": include, "exclude_domains": exclude}
    return {key: ",".join(domains) for key, domains in filters.items() if domains}


def _search_locale_params(
    request: SearchRequest, options: TinyfishSearchOptions | None
) -> dict[str, str]:
    """Location and language, preferring Tinyfish options over request defaults."""
    location = options.location if options is not None else None
    if location is None and request.country_code is not None:
        location = request.country_code.upper()
    language = options.language if options is not None else None
    if language is None:
        language = request.language
    resolved = {"location": location, "language": language}
    return {key: value for key, value in resolved.items() if value is not None}


def _fetch_content(raw_content: Any, item: dict[str, Any]) -> str | None:
    """The document body as text, or ``None`` when the item carries none."""
    if isinstance(raw_content, str):
        return raw_content
    if isinstance(raw_content, (dict, list)):
        return json.dumps(raw_content, ensure_ascii=False)
    highlights = item.get("highlights")
    if raw_content is None and isinstance(highlights, list):
        texts: list[str] = [
            highlight["text"]
            for highlight in highlights
            if isinstance(highlight, dict) and isinstance(highlight.get("text"), str)
        ]
        return "\n\n".join(texts)
    return None


def _fetch_content_type(format_value: Any, raw_content: Any) -> str:
    format_val = str(format_value or "").strip().lower()
    if format_val != "html" and isinstance(raw_content, (dict, list)):
        return "application/json"
    return _FETCH_CONTENT_TYPES.get(format_val, "text/markdown")


def _rate_limit_reason(response: httpx.Response) -> str | None:
    """Return the normalized ``details.reason`` from a Tinyfish error body, if any."""
    try:
        payload: Any = response.json()
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    error = payload.get("error")
    details = error.get("details") if isinstance(error, dict) else payload.get("details")
    if not isinstance(details, dict):
        return None
    reason: object = details.get("reason")
    if not isinstance(reason, str):
        return None
    normalized = reason.strip().lower()
    return normalized or None


def _retry_after_seconds(response: httpx.Response, clock: Callable[[], datetime]) -> int | None:
    """Parse ``Retry-After`` (numeric seconds or HTTP-date) into whole seconds."""
    raw = response.headers.get("retry-after")
    if raw is None:
        return None
    try:
        seconds = float(raw)
    except (TypeError, ValueError, OverflowError):
        retry_at = parse_http_date(raw)
        if retry_at is None:
            return None
        now = clock()
        utc_now = now.astimezone(UTC) if now.tzinfo is not None else now.replace(tzinfo=UTC)
        seconds = (retry_at - utc_now).total_seconds()
    if not math.isfinite(seconds):
        return None
    return max(0, math.ceil(seconds))


def _next_utc_midnight(now: datetime) -> datetime:
    """Return the next 00:00 UTC boundary strictly after ``now``."""
    utc_now = now.astimezone(UTC)
    return datetime(utc_now.year, utc_now.month, utc_now.day, tzinfo=UTC) + timedelta(days=1)


def _response_time(response: httpx.Response, clock: Callable[[], datetime]) -> datetime:
    """Resolve the response timestamp from HTTP ``Date``, falling back to ``clock``."""
    header_date = parse_http_date(response.headers.get("date"))
    if header_date is not None:
        return header_date
    now = clock()
    return now.astimezone(UTC) if now.tzinfo is not None else now.replace(tzinfo=UTC)
