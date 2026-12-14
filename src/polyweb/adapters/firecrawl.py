"""Firecrawl provider adapter built on the official ``firecrawl`` async SDK.

The adapter wraps every SDK call in the shared :class:`ResilientRunner` and
resolves the API key only through the process-wide provider secret resolver.
Absent credentials fail closed as a ``configuration_error`` rather than
falling back to ambient ``FIRECRAWL_API_KEY`` or keyless mode. The trusted
resolver ``api_key`` constructor is sufficient - the SDK manages its own
transport - so no borrowed auth client is needed and the shared client is
never mutated. SDK failures and structurally malformed responses are
normalized to redaction-safe :class:`ProviderOperationError` values.

The SDK returns typed pydantic models (``SearchData`` with a ``web`` list,
``Document`` with ``markdown``); legacy/fake callers may still hand back v1
dicts. Both surfaces are accepted, but only ``web`` results are ever used for
search, and usage evidence is read only from raw mapping payloads.
"""

import inspect
import json
import math
from contextvars import ContextVar
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, cast
from weakref import WeakSet

import httpx
from firecrawl import AsyncFirecrawl
from pydantic import SecretStr

from polyweb.adapters.base import ProviderAdapter
from polyweb.configuration.provider_limits import FIRECRAWL_HOBBY_MONTHLY_USD_PER_CREDIT
from polyweb.infrastructure.dates import parse_iso_datetime
from polyweb.infrastructure.resilience import (
    RETRYABLE_STATUS_CODES,
    ProviderOperationError,
    ResilientRunner,
)
from polyweb.models.contracts import (
    CostEstimate,
    CostSource,
    FetchedDocument,
    FetchRequest,
    FetchResponse,
    ProviderCapabilities,
    ProviderError,
    QuotaSnapshot,
    QuotaSource,
    SearchRequest,
    SearchResponse,
    SearchResult,
    UnitKind,
    UsageEvent,
    UsageOperation,
    parse_decimal,
)
from polyweb.models.provider_limits import (
    AuthMode,
    Confidence,
    NativeUsageSnapshot,
    UsageSyncRequest,
    native_pool_id,
)
from polyweb.models.provider_options import FirecrawlScrapeOptions

__all__ = ["FirecrawlAdapter", "firecrawl_request_credits"]

_NAME = "firecrawl"
_CREDIT_USAGE_URL = "https://api.firecrawl.dev/v2/team/credit-usage"
_RAW_ENVELOPES: ContextVar[list[dict[str, Any]] | None] = ContextVar(
    "firecrawl_raw_envelopes", default=None
)
_WRAPPED_TRANSPORTS: WeakSet[object] = WeakSet()


def parse_credit(value: object) -> Decimal | None:
    """Validate an optional Firecrawl credit value without treating bad data as zero."""

    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        value = str(value)
    try:
        return parse_decimal(value)
    except (TypeError, ValueError):
        return None


def fetch_credits(pages: object = Decimal("1"), modifiers: object = 0) -> Decimal:
    """Return base/page credits plus enabled one-credit modifiers."""

    base = parse_credit(pages)
    extra = parse_credit(modifiers)
    if base is None or extra is None:
        raise ValueError("credit estimate inputs must be finite and non-negative")
    return base + extra


# Documented Firecrawl billing: search bills per started bundle of results and
# then the page cost of each result it scraped; one page costs 1 credit plus
# per-page add-ons for LLM formats and paid options.
_SEARCH_BUNDLE_RESULTS = 10
_SEARCH_BUNDLE_CREDITS = Decimal("2")
_LLM_FORMATS = frozenset({"json", "question", "highlights", "audio", "video"})
_LLM_FORMAT_CREDITS = 4
_PAID_OPTION_CREDITS = 4
_ZERO_DATA_RETENTION_CREDITS = 1


def search_credits(*, results: int, scraped: int, page_credits: Decimal) -> Decimal:
    """Credits for one search: 2 per started bundle of 10 results plus scraped pages."""

    bundles = -(-results // _SEARCH_BUNDLE_RESULTS)
    return bundles * _SEARCH_BUNDLE_CREDITS + scraped * page_credits


def scrape_page_credits(options: FirecrawlScrapeOptions | None) -> Decimal:
    """Credits to scrape one search result, or 0 when no content format is requested.

    PDF pages are not known before the scrape, so they are not counted.
    """

    if options is None or not options.formats:
        return Decimal("0")
    names = {name if isinstance(name, str) else name.type for name in options.formats}
    paid = (options.redact_pii, options.lockdown, options.check_prompt_injection)
    modifiers = _LLM_FORMAT_CREDITS * len(names & _LLM_FORMATS)
    modifiers += _PAID_OPTION_CREDITS * sum(bool(option) for option in paid)
    modifiers += _ZERO_DATA_RETENTION_CREDITS * bool(options.zero_data_retention)
    return fetch_credits(Decimal("1"), modifiers)


def _search_page_credits(request: SearchRequest) -> Decimal:
    return scrape_page_credits(getattr(_provider_options(request), "scrape_options", None))


def _search_includes_web(request: SearchRequest) -> bool:
    sources = getattr(_provider_options(request), "sources", None)
    return not sources or any((s if isinstance(s, str) else s.type) == "web" for s in sources)


def firecrawl_request_credits(request: SearchRequest | FetchRequest) -> Decimal:
    """Expected Firecrawl credits for admission reservation and cost estimates."""

    if isinstance(request, SearchRequest):
        scraped = request.limit if _search_includes_web(request) else 0
        return search_credits(
            results=request.limit, scraped=scraped, page_credits=_search_page_credits(request)
        )
    options = _provider_options(request)
    explicit = set(options.model_fields_set) if options is not None else set()
    updates: dict[str, Any] = {}
    if "formats" not in explicit or not getattr(options, "formats", None):
        updates["formats"] = ("json",) if request.json_extract else ("markdown",)
    if "zero_data_retention" not in explicit:
        updates["zero_data_retention"] = request.zero_data_retention
    effective = (
        options.model_copy(update=updates)
        if options is not None
        else FirecrawlScrapeOptions.model_validate(updates)
    )
    pdf_pages = (
        sum(p.max_pages for p in (options.parsers or ()) if p.type == "pdf" and p.max_pages)
        if options is not None and "parsers" in explicit
        else request.pdf_pages
    )
    return scrape_page_credits(effective) + Decimal(pdf_pages)


def _reported_credits(response_mapping: dict[str, Any]) -> object:
    """The vendor's own charge, from the first of these fields that is present.

    ``usage.credits``, then the envelope's ``creditsUsed``/``credits_used``,
    then the scraped page's ``metadata.creditsUsed``/``metadata.credits_used``.
    """

    usage = response_mapping.get("usage")
    page = _as_mapping(response_mapping.get("data", response_mapping))
    page_meta = _as_mapping(page.get("metadata"))
    candidates = (
        usage.get("credits") if isinstance(usage, dict) else None,
        response_mapping.get("creditsUsed"),
        response_mapping.get("credits_used"),
        page_meta.get("creditsUsed"),
        page_meta.get("credits_used"),
    )
    return next((value for value in candidates if value is not None), None)


def _remaining_credits(value: object) -> Decimal | None:
    """Parse ``remainingCredits``; an overdrawn (negative) balance is exhausted, not unknown."""

    if isinstance(value, (int, float)) and not isinstance(value, bool) and value < 0:
        return Decimal("0") if math.isfinite(value) else None
    return parse_credit(value)


def _credit_snapshot(body: dict[str, Any], provider: str) -> QuotaSnapshot:
    """Build the authoritative snapshot from one credit-usage body."""

    return QuotaSnapshot(
        provider=provider,
        source=QuotaSource.AUTHORITATIVE,
        remaining=_remaining_credits(body.get("remainingCredits")),
        limit=parse_credit(body.get("planCredits")),
        reset_at=_billing_period_end(body.get("billingPeriodEnd")),
        observed_at=datetime.now(UTC),
        unit_kind=UnitKind.CREDIT,
        display_unit="credits",
        metadata={"window": "monthly"},
    )


def _item_value(item: Any, key: str, default: Any = None) -> Any:
    """Read a field from either a raw dict or a pydantic SDK model."""
    if isinstance(item, dict):
        return item.get(key, default)
    return getattr(item, key, default)


def _as_mapping(value: Any) -> dict[str, Any]:
    """Convert raw JSON or an SDK Pydantic model to a JSON-shaped mapping."""

    if isinstance(value, dict):
        return value
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        try:
            result = model_dump(mode="json", exclude_none=True)
        except Exception:
            return {}
        return result if isinstance(result, dict) else {}
    return {}


def _provider_options(request: SearchRequest | FetchRequest) -> Any:
    options = request.provider_options
    if options is None:
        return None
    return getattr(options, "firecrawl", None)


def _option_payload(options: Any) -> tuple[dict[str, Any], set[str]]:
    if options is None:
        return {}, set()
    payload = options.model_dump(mode="json", exclude_none=True)
    return payload, set(options.model_fields_set)


def _response_metadata(
    response: Any,
    *,
    excluded: set[str],
) -> dict[str, Any] | None:
    """Keep response-envelope fields without duplicating result/content data."""

    payload = _as_mapping(response)
    if "data" in payload:
        metadata = {
            key: value
            for key, value in payload.items()
            if key not in excluded and value is not None
        }
    else:
        # Scrape returns a Document directly through the SDK. Only envelope-like
        # fields belong at response level; page metadata and formats are stored
        # on FetchedDocument instead.
        useful = {
            "success",
            "warning",
            "error",
            "request_id",
            "requestId",
            "search_id",
            "searchId",
            "creditsUsed",
            "credits_used",
        }
        metadata = {
            key: value
            for key, value in payload.items()
            if key in useful and key not in excluded and value is not None
        }
    return metadata or None


def _format_key(format_name: str) -> str:
    return {
        "rawHtml": "raw_html",
        "rawBase64": "raw_base64",
        "changeTracking": "change_tracking",
        "question": "answer",
    }.get(format_name, format_name)


def _content_text(value: Any, *, allow_scalar_json: bool = False) -> str | None:
    if isinstance(value, str):
        return value
    if value is None:
        return None
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        # The SDK list is checked above; ty loses the str.join overload.
        return "\n".join(value)  # ty: ignore[unsound-return]
    if not isinstance(value, (dict, list)) and not allow_scalar_json:
        return None
    try:
        return json.dumps(_as_mapping(value) or value, ensure_ascii=False)
    except (TypeError, ValueError):
        return None


class FirecrawlAdapter(ProviderAdapter):
    """Search and fetch operations against the Firecrawl API."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        runner: ResilientRunner | None = None,
        sdk_client: AsyncFirecrawl | None = None,
        api_key: SecretStr | None = None,
    ) -> None:
        """Wrap the caller-owned ``client`` in the shared resilience runner.

        ``sdk_client`` is a test-only seam replacing the real SDK client; the
        caller owns the shared HTTPX client and is responsible for closing it.
        The real SDK manages its own transport, so it needs no explicit close.
        """
        self._client = client
        self._runner = runner or ResilientRunner(client)
        self._api_key = api_key
        self._sdk = sdk_client or self._build_sdk(api_key)
        self._configure_sdk_retries()
        self._install_envelope_capture()
        # Legacy injected doubles predate Firecrawl's credit endpoint; a real
        # SDK (or the explicit endpoint-only seam) uses current pricing.
        self._supports_credit_quota = sdk_client is None or type(sdk_client) is object
        # Only the adapter-created SDK owns a transport this adapter must close;
        # an injected SDK is caller-owned and must never be closed here.
        self._owns_sdk = sdk_client is None

    def _build_sdk(self, api_key: SecretStr | None = None) -> AsyncFirecrawl:
        """Build the SDK with the resolver key only.

        The key comes only from the shared resolver; absent credentials fail
        closed rather than letting the SDK fall back to ambient
        ``FIRECRAWL_API_KEY`` or keyless mode.
        """
        resolved = api_key
        if resolved is None:
            raise self._error("configuration_error", "no Firecrawl API key configured")
        return AsyncFirecrawl(api_key=resolved.get_secret_value())

    def _configure_sdk_retries(self) -> None:
        """Give retry ownership to the charged runner, including injected SDKs."""
        for owner in (self._sdk, getattr(self._sdk, "v2", None)):
            transport = getattr(owner, "async_http_client", None)
            if transport is not None and hasattr(transport, "max_retries"):
                # Firecrawl counts attempts rather than additional retries.
                # One SDK attempt lets ResilientRunner own every resend.
                transport.max_retries = 1

    def _install_envelope_capture(self) -> None:
        """Capture raw HTTP 200 JSON envelopes so dropped ``creditsUsed`` survives."""
        for owner in (getattr(self._sdk, "v2", None), self._sdk):
            transport = getattr(owner, "async_http_client", None)
            post = getattr(transport, "post", None)
            if transport is None or not callable(post) or transport in _WRAPPED_TRANSPORTS:
                continue

            async def _capturing_post(
                *args: Any,
                _orig: Any = post,
                **kwargs: Any,
            ) -> Any:
                http_response = await _orig(*args, **kwargs)
                slot = _RAW_ENVELOPES.get()
                if slot is not None and getattr(http_response, "status_code", None) == 200:
                    try:
                        body = http_response.json()
                    except Exception:
                        body = None
                    if isinstance(body, dict):
                        slot.append(body)
                return http_response

            transport.post = _capturing_post
            _WRAPPED_TRANSPORTS.add(transport)
            break

    async def aclose(self) -> None:
        """Close the adapter-created SDK's transport, never the caller's client.

        The installed ``AsyncFirecrawl`` owns its closeable transport only at
        the nested ``v2.async_http_client`` surface; older SDKs may still
        expose a top-level ``async_http_client``. Both are duck-typed so SDKs
        without such a resource stay a no-op; injected SDKs are caller-owned
        and left untouched.
        """
        if not self._owns_sdk:
            return
        transport = getattr(self._sdk, "v2", None)
        close = getattr(getattr(transport, "async_http_client", None), "close", None)
        if close is None:
            close = getattr(getattr(self._sdk, "async_http_client", None), "close", None)
        if close is not None:
            await close()

    @property
    def name(self) -> str:
        return _NAME

    _CAPABILITIES_QUOTA = ProviderCapabilities(
        search=True, fetch=True, cost_estimate=True, quota=True
    )
    _CAPABILITIES_NO_QUOTA = ProviderCapabilities(
        search=True, fetch=True, cost_estimate=True, quota=False
    )

    @property
    def capabilities(self) -> ProviderCapabilities:
        return (
            self._CAPABILITIES_QUOTA if self._supports_credit_quota else self._CAPABILITIES_NO_QUOTA
        )

    async def _run_capturing_envelope(self, operation: Any) -> tuple[Any, dict[str, Any] | None]:
        envelopes: list[dict[str, Any]] = []
        token = _RAW_ENVELOPES.set(envelopes)
        try:
            response = await self._runner.run(self.name, operation)
        finally:
            _RAW_ENVELOPES.reset(token)
        return response, (envelopes[-1] if envelopes else None)

    async def search(self, request: SearchRequest) -> SearchResponse:
        response, raw_envelope = await self._run_capturing_envelope(
            lambda: self._search_sdk(request)
        )
        try:
            results = [
                self._normalize_result(item, source) for source, item in self._search_data(response)
            ]
            usage = self._usage_event(
                response, UsageOperation.SEARCH, raw_envelope=raw_envelope
            ) or self._estimated_search_usage(request, results)
        except ProviderOperationError:
            raise
        except Exception:
            # A structurally malformed payload must not escape as a raw
            # AttributeError/KeyError/ValidationError after the call succeeded.
            raise self._error("invalid_response", "malformed search response") from None
        provider_metadata = _response_metadata(
            response,
            excluded={"data", "results", "usage", "request_id", "requestId"},
        )
        response_data = _as_mapping(_item_value(response, "data"))
        unnormalized_data = {
            key: value
            for key, value in response_data.items()
            if key not in {"web", "news", "images"}
        }
        if unnormalized_data:
            provider_metadata = {**(provider_metadata or {}), "data": unnormalized_data}
        return SearchResponse(
            query=request.query,
            provider=self.name,
            results=results,
            total_results=len(results),
            usage=usage,
            provider_metadata=provider_metadata,
        )

    async def _search_sdk(self, request: SearchRequest) -> Any:
        try:
            kwargs: dict[str, Any] = {"limit": request.limit}
            options = _provider_options(request)
            option_values, explicitly_set = _option_payload(options)
            defaults: dict[str, Any] = {}
            if request.country_code is not None and "country" not in explicitly_set:
                defaults["country"] = request.country_code
            if request.domains and "include_domains" not in explicitly_set:
                defaults["include_domains"] = list(request.domains)
            kwargs.update(defaults)
            kwargs.update(option_values)
            return await self._traced_http(
                "POST",
                "https://api.firecrawl.dev/v2/search",
                lambda: self._sdk.search(query=request.query, **kwargs),
                on_error=lambda e: self._normalize_error(e, operation=UsageOperation.SEARCH),
            )
        except (httpx.TransportError, ProviderOperationError):
            raise
        except Exception as exc:
            raise self._normalize_error(exc, operation=UsageOperation.SEARCH) from None

    def _search_data(self, response: Any) -> list[tuple[str, Any]]:
        """Return every selected Firecrawl result channel in provider order."""

        response_mapping = _as_mapping(response)
        if response_mapping.get("success") is False:
            raise self._error("invalid_response", "malformed search response") from None
        missing = object()
        data = _item_value(response, "data", missing)
        if data is missing:
            data = response
        if isinstance(data, list):
            return [("web", item) for item in data]

        results: list[tuple[str, Any]] = []
        has_channels = False
        for source in ("web", "news", "images"):
            items = _item_value(data, source, missing)
            if items is missing:
                continue
            has_channels = True
            if items is None:
                continue
            if not isinstance(items, list):
                raise self._error("invalid_response", "malformed search response") from None
            results.extend((source, item) for item in items)
        # Alexandria returns tool contracts, and newer categories may expose
        # result records that do not have URLs. Preserve these native sections
        # in provider_metadata rather than treating an otherwise valid response
        # as malformed or silently discarding its data.
        has_channels = has_channels or any(
            _item_value(data, source, missing) is not missing for source in ("research", "tools")
        )
        if has_channels:
            return results
        raise self._error("invalid_response", "malformed search response") from None

    def _normalize_result(self, item: Any, source: str = "web") -> SearchResult:
        page_metadata = _as_mapping(_item_value(item, "metadata"))
        title = _item_value(item, "title") or page_metadata.get("title") or ""
        url = _item_value(item, "url") or page_metadata.get("url")
        image_url = _item_value(item, "image_url")
        if not url and source == "images":
            url = image_url
        if not isinstance(url, str) or not url:
            raise self._error("invalid_response", "malformed search result item") from None
        snippet = (
            _item_value(item, "description")
            or _item_value(item, "snippet")
            or _item_value(item, "summary")
            or _item_value(item, "markdown")
            or _item_value(item, "highlights")
            or ""
        )
        metadata = {
            key: value
            for key, value in page_metadata.items()
            if key not in {"title", "url", "description", "content_type"} and value is not None
        }
        item_mapping = _as_mapping(item)
        metadata.update(
            {
                key: value
                for key, value in item_mapping.items()
                if key
                not in {
                    "title",
                    "url",
                    "description",
                    "snippet",
                    "date",
                    "published_date",
                    "published_at",
                    "metadata",
                    "summary",
                    "markdown",
                    "highlights",
                }
                and value is not None
            }
        )
        return SearchResult(
            title=title,
            url=cast(Any, url),
            snippet=snippet,
            published_at=parse_iso_datetime(
                _item_value(item, "date")
                or _item_value(item, "published_date")
                or _item_value(item, "published_at")
                or page_metadata.get("published_time")
            ),
            source=source,
            metadata=metadata,
        )

    async def fetch(self, request: FetchRequest) -> FetchResponse:
        response, raw_envelope = await self._run_capturing_envelope(
            lambda: self._fetch_sdk(request)
        )
        try:
            options = _provider_options(request)
            option_values, _explicitly_set = _option_payload(options)
            data = self._document_payload(response)
            content = self._document_data(response, option_values.get("formats"))
            truncated = False
            if request.max_chars is not None and len(content) > request.max_chars:
                content = content[: request.max_chars]
                truncated = True
            page_metadata = _as_mapping(data.get("metadata"))
            document_metadata = self._document_metadata(data, page_metadata)
            if truncated:
                document_metadata["truncated"] = True
            title = data.get("title") or page_metadata.get("title")
            content_type = data.get("content_type") or page_metadata.get("content_type")
            usage = self._usage_event(
                response, UsageOperation.FETCH, raw_envelope=raw_envelope
            ) or self._estimated_fetch_usage(request)
            return FetchResponse(
                provider=self.name,
                document=FetchedDocument(
                    url=request.url,
                    content=content,
                    title=title if isinstance(title, str) else None,
                    content_type=content_type if isinstance(content_type, str) else None,
                    fetched_at=datetime.now(UTC),
                    metadata=document_metadata,
                ),
                usage=usage,
                provider_metadata=_response_metadata(
                    response,
                    excluded={"data", "usage", "request_id", "requestId"},
                ),
            )
        except ProviderOperationError:
            raise
        except Exception:
            # A structurally malformed payload must not escape as a raw
            # AttributeError/KeyError/TypeError after the call succeeded.
            raise self._error("invalid_response", "malformed fetch response") from None

    async def _fetch_sdk(self, request: FetchRequest) -> Any:
        try:
            scrape = self._sdk.scrape
            options = _provider_options(request)
            option_values, explicitly_set = _option_payload(options)
            defaults: dict[str, Any] = {}
            if "formats" not in explicitly_set:
                defaults["formats"] = ["json"] if request.json_extract else ["markdown"]
            if request.pdf_pages > 0 and "parsers" not in explicitly_set:
                defaults["parsers"] = [{"type": "pdf", "max_pages": request.pdf_pages}]
            if request.enhanced and "proxy" not in explicitly_set:
                defaults["proxy"] = "enhanced"
            if request.zero_data_retention and "zero_data_retention" not in explicitly_set:
                defaults["zero_data_retention"] = True
            kwargs: dict[str, Any] = {"url": str(request.url), **defaults, **option_values}
            parameters = inspect.signature(scrape).parameters
            supports_kwargs = any(
                parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
            )
            kwargs = {
                name: value
                for name, value in kwargs.items()
                if supports_kwargs or name in parameters
            }
            return await self._traced_http(
                "POST",
                "https://api.firecrawl.dev/v2/scrape",
                lambda: scrape(**kwargs),
                on_error=lambda e: self._normalize_error(e, operation=UsageOperation.FETCH),
            )
        except (httpx.TransportError, ProviderOperationError):
            raise
        except Exception as exc:
            raise self._normalize_error(exc, operation=UsageOperation.FETCH) from None

    def _document_payload(self, response: Any) -> dict[str, Any]:
        """Return the scrape output mapping from either envelope or SDK model."""

        response_mapping = _as_mapping(response)
        if "data" in response_mapping:
            data = response_mapping["data"]
            if not isinstance(data, dict):
                data = _as_mapping(data)
            if not data:
                raise self._error("invalid_response", "malformed fetch response") from None
            return cast(dict[str, Any], data)
        if response_mapping:
            return response_mapping
        # Compatibility for injected SDK doubles that expose attributes but do
        # not implement Pydantic's model_dump method.
        markdown = getattr(response, "markdown", None)
        if isinstance(markdown, str):
            payload: dict[str, Any] = {"markdown": markdown}
            raw_metadata = getattr(response, "metadata", None)
            metadata = _as_mapping(raw_metadata)
            if not metadata and raw_metadata is not None:
                status_code = getattr(raw_metadata, "statusCode", None)
                error = getattr(raw_metadata, "error", None)
                metadata = {}
                if status_code is not None:
                    metadata["statusCode"] = status_code
                if error is not None:
                    metadata["error"] = error
            if metadata:
                payload["metadata"] = metadata
            return payload
        raise self._error("invalid_response", "malformed fetch response") from None

    def _document_data(self, response: Any, formats: Any = None) -> str:
        """Choose a requested textual format, falling back to returned content."""

        data = self._document_payload(response)
        raw_metadata = data.get("metadata")
        metadata = raw_metadata if isinstance(raw_metadata, dict) else {}
        status_code = metadata.get("statusCode")
        error = metadata.get("error")
        if status_code == 403 or (
            status_code is None
            and isinstance(error, str)
            and ("403" in error or "blocked" in error.lower())
        ):
            raise self._error(
                "bot_blocked",
                f"target site blocked automated access: {error or 'HTTP 403'}",
                status=403,
            )
        if status_code == 404:
            raise self._error(
                "not_found",
                f"target document not found: {error or 'HTTP 404'}",
                status=404,
            )
        if isinstance(status_code, int) and status_code >= 400:
            raise self._error(
                "http_error",
                f"target site returned HTTP {status_code}: {error or ''}",
                status=status_code,
            )
        format_names: list[str] = []
        if isinstance(formats, (list, tuple)):
            for format_option in formats:
                name = (
                    format_option
                    if isinstance(format_option, str)
                    else format_option.get("type")
                    if isinstance(format_option, dict)
                    else None
                )
                if isinstance(name, str):
                    format_names.append(name)
        preferred = [(_format_key(name), name == "json") for name in format_names]
        preferred.extend(
            [
                ("markdown", False),
                ("summary", False),
                ("html", False),
                ("raw_html", False),
                ("json", True),
                ("highlights", False),
                ("answer", False),
                ("links", False),
                ("images", False),
                ("screenshot", False),
                ("audio", False),
                ("video", False),
                ("change_tracking", False),
                ("branding", False),
                ("product", False),
                ("menu", False),
                ("raw_base64", False),
            ]
        )
        seen: set[str] = set()
        for key, allow_scalar_json in preferred:
            if key in seen:
                continue
            seen.add(key)
            content = _content_text(data.get(key), allow_scalar_json=allow_scalar_json)
            if content is not None:
                return content
        raise self._error("invalid_response", "malformed fetch response") from None

    def _document_metadata(
        self,
        data: dict[str, Any],
        page_metadata: dict[str, Any],
    ) -> dict[str, Any]:
        metadata = {
            key: value
            for key, value in page_metadata.items()
            if key not in {"title", "url", "content_type"} and value is not None
        }
        for key in (
            "summary",
            "html",
            "raw_html",
            "json",
            "links",
            "images",
            "screenshot",
            "audio",
            "video",
            "answer",
            "highlights",
            "actions",
            "change_tracking",
            "branding",
            "product",
            "menu",
            "pages",
            "blocks",
        ):
            if data.get(key) is not None:
                metadata[key] = data[key]
        return metadata

    async def estimate_cost(self, request: SearchRequest | FetchRequest) -> CostEstimate:
        if not self._supports_credit_quota:
            operation = (
                UsageOperation.SEARCH
                if isinstance(request, SearchRequest)
                else UsageOperation.FETCH
            )
            return CostEstimate(
                provider=self.name,
                operation=operation,
                units=Decimal("0"),
                currency="credits",
                notes="pricing unavailable on legacy SDK surface",
            )
        operation = (
            UsageOperation.SEARCH if isinstance(request, SearchRequest) else UsageOperation.FETCH
        )
        units = firecrawl_request_credits(request)
        return CostEstimate(
            provider=self.name,
            operation=operation,
            units=units,
            currency="CREDIT",
            notes="local estimate; vendor billing may settle asynchronously",
        )

    def _usage_event(
        self,
        response: Any,
        operation: UsageOperation,
        *,
        raw_envelope: dict[str, Any] | None = None,
    ) -> UsageEvent | None:
        """Return an event when an envelope or scrape metadata reports credits."""

        source_mapping = raw_envelope if raw_envelope is not None else _as_mapping(response)
        raw_credits = _reported_credits(source_mapping)
        if raw_credits is None and raw_envelope is not None:
            response_mapping = _as_mapping(response)
            raw_credits = _reported_credits(response_mapping)
            if raw_credits is not None:
                source_mapping = response_mapping
        if raw_credits is None:
            return None
        # A charge must be a JSON number; text is malformed even when numeric.
        credits = None if isinstance(raw_credits, str) else parse_credit(raw_credits)
        if credits is None:
            raise self._error("invalid_response", "malformed usage in response") from None
        return UsageEvent(
            provider=self.name,
            operation=operation,
            units=credits,
            unit_kind=UnitKind.CREDIT,
            display_unit="credits",
            cost_usd=credits * FIRECRAWL_HOBBY_MONTHLY_USD_PER_CREDIT,
            cost_source=CostSource.ESTIMATED,
            observed_at=datetime.now(UTC),
            request_id=source_mapping.get("request_id") or source_mapping.get("requestId"),
        )

    def _estimated_search_usage(
        self, request: SearchRequest, results: list[SearchResult]
    ) -> UsageEvent | None:
        """Price a search whose ``creditsUsed`` the SDK's ``SearchData`` dropped.

        The event is marked as an estimate. Legacy injected SDK doubles predate
        current pricing, so they stay unpriced, as in ``estimate_cost``.
        """

        if not self._supports_credit_quota:
            return None
        units = search_credits(
            results=len(results),
            scraped=sum(result.source == "web" for result in results),
            page_credits=_search_page_credits(request),
        )
        return UsageEvent(
            provider=self.name,
            operation=UsageOperation.SEARCH,
            units=units,
            unit_kind=UnitKind.CREDIT,
            display_unit="credits",
            cost_usd=units * FIRECRAWL_HOBBY_MONTHLY_USD_PER_CREDIT,
            cost_source=CostSource.ESTIMATED,
            observed_at=datetime.now(UTC),
            metadata={"estimated": True, "metering_gap": True},
        )

    def _estimated_fetch_usage(self, request: FetchRequest) -> UsageEvent | None:
        """Price a scrape when Firecrawl omits reported credits."""

        if not self._supports_credit_quota:
            return None
        units = firecrawl_request_credits(request)
        return UsageEvent(
            provider=self.name,
            operation=UsageOperation.FETCH,
            units=units,
            unit_kind=UnitKind.CREDIT,
            display_unit="credits",
            cost_usd=units * FIRECRAWL_HOBBY_MONTHLY_USD_PER_CREDIT,
            cost_source=CostSource.ESTIMATED,
            observed_at=datetime.now(UTC),
            metadata={"estimated": True, "metering_gap": True},
        )

    async def quota(self) -> QuotaSnapshot | None:
        """Poll Firecrawl's authoritative credit-usage endpoint."""

        resolved = self._api_key
        if resolved is None:
            raise self._error("configuration_error", "no Firecrawl API key configured")
        response = await self._runner.run(
            self.name, lambda: self._quota_request(resolved.get_secret_value())
        )
        if response.is_error:
            raise self._quota_status_error(response.status_code)
        return _credit_snapshot(self._usage_body(response), self.name)

    def _quota_status_error(self, status: int) -> ProviderOperationError:
        """Classify a failed credit-usage poll: 402 is terminal, 429/5xx retryable."""

        if status == 402:
            return self._quota_exhausted()
        return self._error(
            "http_error",
            f"HTTP {status}",
            retryable=status in RETRYABLE_STATUS_CODES,
            status=status,
        )

    async def usage_snapshot(self, request: UsageSyncRequest) -> NativeUsageSnapshot | None:
        """Poll Firecrawl's credit usage endpoint and return a native snapshot."""

        if not self._supports_credit_quota or self._api_key is None:
            return None
        try:
            response = await self._quota_request(self._api_key.get_secret_value())
        except httpx.TransportError as exc:
            raise self._error(
                "network_error", f"Firecrawl quota transport error: {exc}", retryable=True
            ) from exc
        except Exception as exc:
            raise self._error(
                "vendor_error", f"Firecrawl quota request failed: {exc}", retryable=False
            ) from exc

        if response.status_code == 402:
            return self._usage_snapshot_from(
                request,
                source="vendor_402",
                confidence=Confidence.OBSERVED,
                remaining=Decimal("0"),
                allowance=None,
                reset_at=None,
            )

        if response.status_code == 200:
            body = self._usage_body(response)
            return self._usage_snapshot_from(
                request,
                source="vendor_api",
                confidence=Confidence.AUTHORITATIVE,
                remaining=_remaining_credits(body.get("remainingCredits")),
                allowance=parse_credit(body.get("planCredits")),
                reset_at=_billing_period_end(body.get("billingPeriodEnd")),
            )

        raise self._error(
            "vendor_error",
            f"Firecrawl credit usage returned HTTP {response.status_code}",
            retryable=response.status_code in RETRYABLE_STATUS_CODES,
            status=response.status_code,
        )

    def _usage_body(self, response: httpx.Response) -> dict[str, Any]:
        """The credit-usage object from a 200 response, unwrapping ``data``."""
        try:
            payload = response.json()
        except Exception:
            raise self._error(
                "invalid_response", "malformed quota JSON response", retryable=False
            ) from None
        if not isinstance(payload, dict):
            raise self._error("invalid_response", "malformed quota response shape", retryable=False)
        raw_body = payload.get("data")
        return raw_body if isinstance(raw_body, dict) else payload

    def _usage_snapshot_from(
        self,
        request: UsageSyncRequest,
        *,
        source: str,
        confidence: Confidence,
        remaining: Decimal | None,
        allowance: Decimal | None,
        reset_at: datetime | None,
    ) -> NativeUsageSnapshot:
        return NativeUsageSnapshot(
            pool_id=native_pool_id(self.name, AuthMode.KEYED, UnitKind.CREDIT),
            provider=self.name,
            auth_mode=AuthMode.KEYED,
            native_unit=UnitKind.CREDIT,
            observed_at=request.observed_at,
            source=source,
            confidence=confidence,
            remaining=remaining,
            allowance=allowance,
            reset_at=reset_at,
            credential_generation=request.credential_generation,
            plan_name=_plan_name(allowance),
            usage_url="https://firecrawl.dev/app/settings",
        )

    async def _quota_request(self, api_key: str) -> httpx.Response:
        return await self._client.get(
            _CREDIT_USAGE_URL,
            headers={"Authorization": f"Bearer {api_key}"},
        )

    async def quota_after_error(self, status: int | None) -> QuotaSnapshot | None:
        """Refresh usage on an exhaustion/rate signal without polling every call."""

        if status not in (402, 429) or not self._supports_credit_quota:
            return None
        return await self.quota()

    def _normalize_error(
        self,
        exc: Exception,
        *,
        operation: UsageOperation = UsageOperation.FETCH,
    ) -> ProviderOperationError:
        status = self._status_code(exc)
        if status == 402:
            return self._quota_exhausted()
        if status == 408:
            if operation is UsageOperation.SEARCH:
                return self._error(
                    "timeout_error",
                    "Firecrawl search request timed out.",
                    retryable=True,
                    status=408,
                )
            return self._error(
                "scrape_timeout",
                "Firecrawl scrape request timed out.",
                retryable=True,
                status=408,
            )
        if status == 403:
            return self._error(
                "forbidden",
                "Firecrawl request forbidden",
                retryable=False,
                status=403,
            )
        if status is not None:
            return self._error(
                "http_error",
                f"HTTP {status}",
                retryable=status in RETRYABLE_STATUS_CODES,
                status=status,
            )
        # The class name carries no payload or secret; raw exceptions are never
        # exposed.
        return self._error("firecrawl_error", type(exc).__name__)

    def _quota_exhausted(self) -> ProviderOperationError:
        return self._error(
            "quota_exhausted",
            "Firecrawl is out of credits. Wait until reset or upgrade.",
            retryable=False,
            status=402,
        )

    def _status_code(self, exc: Exception) -> int | None:
        """Extract a real HTTP status from httpx or status-bearing SDK errors.

        The SDK raises ``FirecrawlError`` subclasses carrying ``status_code``;
        those map exactly like httpx ``HTTPStatusError`` so retries follow the
        shared HTTP policy and no raw body/message ever leaks out.
        """
        if isinstance(exc, httpx.HTTPStatusError):
            return exc.response.status_code
        status = getattr(exc, "status_code", None)
        if isinstance(status, bool) or not isinstance(status, int):
            return None
        return status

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


# Display names for Firecrawl's documented monthly credit allowances.
_PLAN_NAMES: dict[Decimal, str] = {
    Decimal("1000"): "Free plan (1,000 monthly credits)",
    Decimal("5000"): "Hobby plan (5,000 monthly credits)",
    Decimal("100000"): "Standard plan (100,000 monthly credits)",
}
_DEFAULT_PLAN_NAME = _PLAN_NAMES[Decimal("1000")]


def _plan_name(limit: Decimal | None) -> str:
    if limit is None:
        return _DEFAULT_PLAN_NAME
    return _PLAN_NAMES.get(limit, f"Documented plan ({limit} monthly credits)")


def _billing_period_end(value: object) -> datetime | None:
    """Parse ``billingPeriodEnd`` as an aware UTC datetime, or ``None``.

    A naive timestamp is read as UTC; text that is not ISO 8601, or whose UTC
    conversion leaves the datetime range, is unknown rather than an error.
    """
    if not isinstance(value, str):
        return None
    try:
        reset_at = datetime.fromisoformat(value)
        if reset_at.tzinfo is None:
            reset_at = reset_at.replace(tzinfo=UTC)
        return reset_at.astimezone(UTC)
    except (ValueError, OverflowError):
        return None
