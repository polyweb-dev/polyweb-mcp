"""Pure ScrapeCreators Search response normalizer.

Projects any ScrapeCreators Search discovery JSON response into deterministic,
bounded :class:`SearchResult` objects with validated public URLs, URL
deduplication, ``limit`` enforcement, opaque continuation cursor extraction
(omitted on terminal pages), and safe ``provider_metadata``. Strips raw billing
envelopes, private contact fields, secrets, and diagnostics.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Final, cast

from pydantic import ValidationError

from polyweb.adapters._scrapecreators_search_items import (
    extract_collection_items,
    project_search_item,
)
from polyweb.adapters._scrapecreators_support import (
    ScrapeCreatorsNormalizedSearch,
    ScrapeCreatorsPayloadError,
    check_upstream_errors,
    extract_next_cursor,
)
from polyweb.adapters.base import parse_error_record
from polyweb.models.contracts import SearchResponse, SearchResult
from polyweb.models.scrapecreators.descriptor import ScrapeCreatorsRouteDescriptor

__all__ = [
    "build_scrapecreators_search_response",
    "normalize_scrapecreators_search_response",
]

_VENDOR_TOTAL_KEYS: Final[tuple[str, ...]] = (
    "searchResultsCount",
    "totalAds",
    "total_products",
    "total",
    "result_count",
    "number_of_ads_estimate",
    "total_media_count",
)


def _extract_vendor_total(payload: Mapping[str, Any]) -> int | None:
    for key in _VENDOR_TOTAL_KEYS:
        val = payload.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            return val
    return None


def _normalize_single_item(
    raw: Any,
    *,
    descriptor: ScrapeCreatorsRouteDescriptor,
    bucket: str,
    reference: datetime,
) -> SearchResult | None:
    if not isinstance(raw, Mapping):
        return None
    projected = project_search_item(raw, descriptor=descriptor, bucket=bucket, reference=reference)
    if projected is None:
        return None
    title, url, snippet, source, published_at, score, metadata = projected
    try:
        return SearchResult(
            title=title,
            url=cast(Any, url),
            snippet=snippet,
            published_at=published_at,
            source=source,
            score=score,
            metadata=metadata,
        )
    except ValidationError:
        return None


def _collect_deduplicated_results(
    raw_items: list[tuple[str, Any]],
    *,
    descriptor: ScrapeCreatorsRouteDescriptor,
    limit: int,
    reference: datetime,
) -> tuple[list[SearchResult], list[dict[str, object]]]:
    results: list[SearchResult] = []
    parse_errors: list[dict[str, object]] = []
    seen_urls: set[str] = set()
    for index, (bucket, raw_item) in enumerate(raw_items):
        normalized = _normalize_single_item(
            raw_item, descriptor=descriptor, bucket=bucket, reference=reference
        )
        if normalized is None:
            parse_errors.append(parse_error_record(index))
            continue
        url_key = str(normalized.url)
        if url_key in seen_urls:
            continue
        seen_urls.add(url_key)
        results.append(normalized)
        if len(results) >= limit:
            break
    return results, parse_errors


def _build_search_provider_metadata(
    payload: Mapping[str, Any],
    descriptor: ScrapeCreatorsRouteDescriptor,
    *,
    next_cursor: str | None,
    continuation_binding: str | None,
) -> dict[str, Any]:
    provider_metadata: dict[str, Any] = {
        "route_id": descriptor.normalizer or descriptor.route_id,
        "platform": descriptor.platform,
        "resource": descriptor.resource,
    }
    if continuation_binding is not None:
        provider_metadata["continuation_binding"] = continuation_binding
    if next_cursor is not None:
        provider_metadata["next_cursor"] = next_cursor
    if (vendor_total := _extract_vendor_total(payload)) is not None:
        provider_metadata["vendor_total_results"] = vendor_total
    return provider_metadata


def normalize_scrapecreators_search_response(
    payload: Any,
    *,
    descriptor: ScrapeCreatorsRouteDescriptor,
    query: str,
    limit: int = 10,
    continuation_binding: str | None = None,
    now: datetime | None = None,
) -> ScrapeCreatorsNormalizedSearch:
    """Normalize one ScrapeCreators Search JSON response into deduplicated ``SearchResult`` rows."""
    del query
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("limit must be a positive integer")
    if not isinstance(payload, Mapping):
        raise ScrapeCreatorsPayloadError("malformed ScrapeCreators search payload")
    check_upstream_errors(payload, descriptor)

    found_collection, raw_items = extract_collection_items(payload, descriptor)
    if not found_collection:
        raise ScrapeCreatorsPayloadError(
            f"ScrapeCreators search response for {descriptor.route_id!r} "
            "is missing expected results collection"
        )

    reference = now if now is not None else datetime.now(UTC)
    results, parse_errors = _collect_deduplicated_results(
        raw_items, descriptor=descriptor, limit=limit, reference=reference
    )
    next_cursor = extract_next_cursor(payload, descriptor)
    provider_metadata = _build_search_provider_metadata(
        payload,
        descriptor,
        next_cursor=next_cursor,
        continuation_binding=continuation_binding,
    )
    return ScrapeCreatorsNormalizedSearch(
        results=results,
        provider_metadata=provider_metadata,
        next_cursor=next_cursor,
        total_results=len(results),
        parse_errors=tuple(parse_errors),
    )


def build_scrapecreators_search_response(
    normalized: ScrapeCreatorsNormalizedSearch,
    *,
    query: str,
    provider: str = "scrapecreators",
) -> SearchResponse:
    """Wrap one ``ScrapeCreatorsNormalizedSearch`` into a contract ``SearchResponse``."""
    return SearchResponse(
        query=query,
        provider=provider,
        results=normalized.results,
        total_results=normalized.total_results,
        provider_metadata=dict(normalized.provider_metadata),
        truncated=normalized.truncated,
    )
