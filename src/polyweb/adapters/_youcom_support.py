"""Private helpers for the You.com (YDC Index) adapter.

The URL/date/metadata normalization helpers used by
:mod:`polyweb.adapters.youcom`. The adapter module re-exports each name
so imports of ``polyweb.adapters.youcom`` keep working unchanged. The
borrowed HTTPX transport lives in
:mod:`polyweb.infrastructure.borrowed_transport`.
"""

import json
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from math import isfinite
from typing import Any
from urllib.parse import urlsplit

import httpx

from polyweb.infrastructure.dates import parse_iso_datetime
from polyweb.models.contracts import (
    CostSource,
    FetchRequest,
    QuotaSnapshot,
    QuotaSource,
    SearchRequest,
    SearchResult,
    UnitKind,
    UsageEvent,
    UsageOperation,
    parse_decimal,
)
from polyweb.models.provider_options import YouExtractionOptions, YouSearchOptions

# Published unit prices in USD: Web Search at $5 per 1,000 calls and contents
# fetch per URL. ``estimate_cost`` and quota mapping share the same constants.
_SEARCH_UNIT_PRICE = Decimal("0.005")
_FETCH_UNIT_PRICE = Decimal("0.001")
_BALANCE_URL = "https://api.you.com/v1/billing/account_balance"
_MAX_SEARCH_RESULTS = 100
_SEARCH_URL = "https://ydc-index.io/v1/search"
_CONTENTS_URL = "https://ydc-index.io/v1/contents"
_USAGE_HEADER = "X-YDC-Usage"


def _search_livecrawls_pages(request: SearchRequest) -> bool:
    options = request.provider_options.you if request.provider_options is not None else None
    if options is None:
        return False
    return options.livecrawl is not None or (
        options.extraction is not None
        and options.extraction.mode == "full_page"
        and options.extraction.source in (None, "blend", "fetch")
    )


def you_request_usd(request: SearchRequest | FetchRequest) -> Decimal:
    """Estimate expected You.com USD cost for admission and ``estimate_cost``."""
    if isinstance(request, FetchRequest):
        return _FETCH_UNIT_PRICE * Decimal(request.url_count)
    if not _search_livecrawls_pages(request):
        return _SEARCH_UNIT_PRICE
    return _SEARCH_UNIT_PRICE + _FETCH_UNIT_PRICE * Decimal(min(request.limit, _MAX_SEARCH_RESULTS))


def _estimated_search_usd(request: SearchRequest, results: Sequence[SearchResult]) -> Decimal:
    """Estimate completed You.com search USD cost from returned live-crawled pages."""
    if not _search_livecrawls_pages(request):
        return _SEARCH_UNIT_PRICE
    live_pages = sum(
        isinstance(c := r.metadata.get("contents"), dict)
        and isinstance(c.get("markdown") or c.get("html"), str)
        for r in results
    )
    return _SEARCH_UNIT_PRICE + _FETCH_UNIT_PRICE * Decimal(live_pages)


def _reported_usage_header(
    response: httpx.Response,
    operation: UsageOperation,
    *,
    observed_at: datetime,
    parse_errors: Sequence[dict[str, object]] = (),
) -> UsageEvent | None:
    """Parse vendor-reported usage from You.com's ``X-YDC-Usage`` header, if present."""
    raw = response.headers.get(_USAGE_HEADER)
    if not raw or not raw.strip():
        return None
    try:
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            return None
        raw_cost = payload.get("estimated_cost_usd")
        raw_cost = payload.get("cost_usd") if raw_cost is None else raw_cost
        if isinstance(raw_cost, float):
            if not isfinite(raw_cost):
                return None
            raw_cost = str(raw_cost)
        cost_usd = parse_decimal(raw_cost)
    except (TypeError, ValueError):
        return None
    metadata: dict[str, Any] = {}
    if isinstance(raw_usage := payload.get("usage"), list):
        skus = [
            {"sku": e["sku"], "count": e["count"]}
            for e in raw_usage
            if isinstance(e, dict) and isinstance(e.get("sku"), str) and type(e.get("count")) is int
        ]
        if skus:
            metadata["skus"] = skus
    if isinstance(payload.get("pricing"), str):
        metadata["pricing"] = payload["pricing"]
    if parse_errors:
        metadata["parse_errors"] = list(parse_errors)
    return UsageEvent(
        provider="you",
        operation=operation,
        units=cost_usd,
        unit_kind=UnitKind.USD,
        display_unit="USD",
        cost_usd=cost_usd,
        cost_source=CostSource.REPORTED,
        observed_at=observed_at,
        metadata=metadata,
    )


def _search_domain_params(
    request: SearchRequest, options: YouSearchOptions | None
) -> dict[str, list[str]]:
    include_domains = options.include_domains if options is not None else None
    if include_domains is None:
        include_domains = request.domains
    params: dict[str, list[str]] = {}
    if include_domains:
        params["include_domains"] = list(include_domains)
    if options is not None:
        for key in ("exclude_domains", "boost_domains"):
            value = getattr(options, key)
            if value:
                params[key] = list(value)
    return params


async def _search_request(client: httpx.AsyncClient, request: SearchRequest) -> httpx.Response:
    payload: dict[str, Any] = {
        "query": request.query,
        "count": min(request.limit, _MAX_SEARCH_RESULTS),
    }

    options = request.provider_options.you if request.provider_options is not None else None
    payload.update(_search_domain_params(request, options))
    payload.update(_search_locale_params(request, options))
    if options is not None:
        payload.update(_search_option_params(options))
    return await client.post(_SEARCH_URL, json=payload)


def _search_locale_params(
    request: SearchRequest, options: YouSearchOptions | None
) -> dict[str, str]:
    """Country and language, preferring You.com options over request defaults."""
    country = options.country if options is not None else None
    language = options.language if options is not None else None
    resolved = {
        "country": country if country is not None else request.country_code,
        "language": language if language is not None else request.language,
    }
    return {key: value for key, value in resolved.items() if value is not None}


_SEARCH_SCALAR_OPTIONS = (
    "freshness",
    "offset",
    "safesearch",
    "knowledge",
    "strict_operators",
    "crawl_timeout",
    "livecrawl",
)


def _search_option_params(options: YouSearchOptions) -> dict[str, Any]:
    params: dict[str, Any] = {}
    for key in _SEARCH_SCALAR_OPTIONS:
        value = getattr(options, key)
        if value is not None:
            params[key] = value
    if options.livecrawl_formats is not None:
        params["livecrawl_formats"] = list(options.livecrawl_formats)
    if options.extraction is not None:
        params["extraction"] = _extraction_payload(options.extraction)
    return params


def _extraction_payload(extraction: YouExtractionOptions) -> dict[str, Any]:
    payload: dict[str, Any] = {"extraction_mode": extraction.mode}
    if extraction.source is not None:
        payload["extraction_source"] = extraction.source
    if extraction.highlights is not None:
        payload["highlights"] = extraction.highlights.model_dump(exclude_none=True)
    if extraction.full_page is not None:
        payload["full_page"] = extraction.full_page.model_dump(exclude_none=True)
    return payload


async def _fetch_request(client: httpx.AsyncClient, request: FetchRequest) -> httpx.Response:
    options = request.provider_options.you if request.provider_options is not None else None
    payload: dict[str, Any] = {
        "urls": [str(request.url)],
        "formats": (
            list(options.formats)
            if options is not None and options.formats is not None
            else ["markdown", "metadata"]
        ),
    }
    payload["max_age"] = (
        options.max_age if options is not None and options.max_age is not None else 0
    )
    if options is not None and options.crawl_timeout is not None:
        payload["crawl_timeout"] = options.crawl_timeout
    return await client.post(
        _CONTENTS_URL,
        json=payload,
    )


def _parse_published_at(value: Any) -> datetime | None:
    """Parse You.com's ISO-8601 date fields (``publish_date``, ``page_age``)."""
    return parse_iso_datetime(value)


def _safe_url(value: Any) -> bool:
    """True only for http(s) URL strings; other schemes and junk are dropped."""
    return isinstance(value, str) and urlsplit(value).scheme in ("http", "https")


def _safe_metadata(item: Any) -> dict[str, Any]:
    """Copy the requested safe http(s) media fields verbatim into metadata."""
    metadata: dict[str, Any] = {}
    for key in ("thumbnail_url", "favicon_url"):
        if _safe_url(item.get(key)):
            metadata[key] = item[key]
    return metadata


def _match_page(pages: list[Any], target: str) -> dict[str, Any] | None:
    """The first page whose URL is equivalent to the requested target."""
    return next(
        (
            page
            for page in pages
            if isinstance(page, dict) and _same_url(str(page.get("url") or ""), target)
        ),
        None,
    )


def _page_metadata(match: dict[str, Any], truncated: bool) -> dict[str, Any]:
    """The truncation flag plus the page's OpenGraph site metadata, if any."""
    metadata: dict[str, Any] = {"truncated": True} if truncated else {}
    page_metadata = match.get("metadata")
    if not isinstance(page_metadata, dict):
        return metadata
    if isinstance(page_metadata.get("site_name"), str):
        metadata["site_name"] = page_metadata["site_name"]
    if _safe_url(page_metadata.get("favicon_url")):
        metadata["favicon_url"] = page_metadata["favicon_url"]
    return metadata


def _path_key(path: str) -> str:
    """Bare-origin slash forms are equivalent; elsewhere the slash is significant."""
    return "/" if path in ("", "/") else path


def _same_url(left: str, right: str) -> bool:
    """Compare URLs case-insensitively for scheme/host, path/query case preserved.

    You.com normalizes a bare origin to a trailing slash (``example.com`` ->
    ``example.com/``), so only those slash forms are interchangeable; a
    non-empty path keeps its trailing slash significance (``/docs`` != ``/docs/``).
    """
    try:
        left_parts, right_parts = urlsplit(left), urlsplit(right)
    except ValueError:
        return left == right
    return (
        left_parts.scheme.lower() == right_parts.scheme.lower()
        and left_parts.netloc.lower() == right_parts.netloc.lower()
        and _path_key(left_parts.path) == _path_key(right_parts.path)
        and left_parts.query == right_parts.query
        and left_parts.fragment == right_parts.fragment
    )


def _quota_balance(payload: Any) -> int | float:
    """Extract the balance USD-cents; invalid payloads raise ``ValueError``."""
    data = payload.get("data") if isinstance(payload, dict) else None
    attributes = data.get("attributes") if isinstance(data, dict) else None
    if not isinstance(attributes, dict):
        raise ValueError("quota payload is not a mapping")
    value = attributes.get("balance")
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not isfinite(value)
        or value < 0
    ):
        raise ValueError("quota balance is not a finite non-negative number")
    return value


def _quota_snapshot(provider: str, balance: int | float) -> QuotaSnapshot:
    """Expose the USD balance plus floored search and fetch equivalents."""
    balance_usd = Decimal(str(balance)) / Decimal("100")
    search_calls = balance_usd // _SEARCH_UNIT_PRICE
    fetch_calls = balance_usd // _FETCH_UNIT_PRICE
    return QuotaSnapshot(
        provider=provider,
        source=QuotaSource.ESTIMATED,
        remaining=balance_usd,
        limit=None,
        reset_at=None,
        observed_at=datetime.now(UTC),
        unit_kind=UnitKind.USD,
        display_unit="USD",
        metadata={
            "balance_usd": balance_usd,
            "search_calls": search_calls,
            "fetch_calls": fetch_calls,
        },
    )


def _estimated_quota(payload: Any, provider: str) -> QuotaSnapshot:
    """Map the account-balance payload to an estimated USD snapshot.

    The ``balance`` is the remaining USD credit balance in cents. It must be a
    real, finite, non-negative number; bools, strings, absent or non-mapping
    structure, NaN/inf, and negatives raise ``ValueError`` (the adapter
    surfaces it as the redaction-safe ``invalid_response`` error, so the raw
    payload never leaks). Remaining is the authoritative USD balance; the
    metadata carries floored Web Search and contents-call equivalents. The
    vendor exposes no plan limit or reset, so both stay ``None``.
    """
    return _quota_snapshot(provider, _quota_balance(payload))
