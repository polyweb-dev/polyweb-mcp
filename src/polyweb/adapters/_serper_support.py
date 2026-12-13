"""Pure request builders, response normalizers, and credit helpers for Serper.dev.

All helpers in this module are pure and perform no HTTP I/O, so they can be
tested deterministically and reused by the Serper.dev adapter and credit
accounting layers.
"""

from collections.abc import Mapping
from typing import Any, Final, cast
from urllib.parse import quote

from pydantic import AnyHttpUrl, TypeAdapter, ValidationError

from polyweb.infrastructure.dates import parse_iso_datetime
from polyweb.models.contracts import FetchRequest, SearchRequest, SearchResult
from polyweb.models.provider_options import (
    SerperFetchOptions,
    SerperSearchOptions,
    SerperSearchType,
)

__all__ = [
    "SERPER_SCRAPE_MAX_RESERVATION_CREDITS",
    "SERPER_SCRAPE_URL",
    "SERPER_SEARCH_BASE_URL",
    "build_serper_scrape_payload",
    "build_serper_search_payload",
    "estimate_serper_search_credits",
    "normalize_serper_scrape_response",
    "normalize_serper_search_response",
    "serper_search_endpoint",
]

SERPER_SEARCH_BASE_URL: Final[str] = "https://google.serper.dev"
SERPER_SCRAPE_URL: Final[str] = "https://scrape.serper.dev"
SERPER_SCRAPE_MAX_RESERVATION_CREDITS: Final[int] = 10

_HTTP_URL_ADAPTER: Final[TypeAdapter[AnyHttpUrl]] = TypeAdapter(AnyHttpUrl)
_URL_METADATA_KEYS: Final[frozenset[str]] = frozenset(
    {"website", "imageUrl", "thumbnailUrl", "pdfUrl"}
)

_VERTICAL_LIST_KEYS: Final[dict[SerperSearchType, str]] = {
    "search": "organic",
    "news": "news",
    "images": "images",
    "videos": "videos",
    "scholar": "organic",
    "patents": "organic",
    "shopping": "shopping",
    "places": "places",
    "maps": "places",
}

_OPTIONAL_SEARCH_FIELDS: Final[tuple[str, ...]] = (
    "location",
    "tbs",
    "page",
    "autocorrect",
    "ll",
)

_RESULT_METADATA_KEYS: Final[tuple[str, ...]] = (
    "position",
    "date",
    "source",
    "imageUrl",
    "imageWidth",
    "imageHeight",
    "thumbnailUrl",
    "domain",
    "duration",
    "channel",
    "publicationInfo",
    "citedBy",
    "year",
    "pdfUrl",
    "publicationNumber",
    "assignee",
    "inventor",
    "priorityDate",
    "filingDate",
    "grantDate",
    "publicationDate",
    "price",
    "delivery",
    "productId",
    "rating",
    "ratingCount",
    "address",
    "latitude",
    "longitude",
    "phoneNumber",
    "website",
    "openingHours",
    "priceLevel",
    "placeId",
    "cid",
    "category",
    "types",
    "sitelinks",
    "attributes",
)

_TOP_LEVEL_METADATA_KEYS: Final[tuple[str, ...]] = (
    "searchParameters",
    "knowledgeGraph",
    "answerBox",
    "peopleAlsoAsk",
    "relatedSearches",
    "ll",
)

_SCRAPE_METADATA_KEYS: Final[tuple[str, ...]] = (
    "metadata",
    "links",
    "images",
    "videos",
)


def serper_search_endpoint(search_type: SerperSearchType) -> str:
    """Return the Serper.dev search endpoint URL for a validated vertical."""
    if search_type not in _VERTICAL_LIST_KEYS:
        raise ValueError(f"unsupported Serper search_type: {search_type!r}")
    return f"{SERPER_SEARCH_BASE_URL}/{search_type}"


def estimate_serper_search_credits(
    limit: int | None,
    search_type: SerperSearchType = "search",
) -> int:
    """Estimate Serper.dev search credits prior to executing a search call."""
    if search_type == "maps":
        return 3
    if search_type == "shopping" or (limit is not None and limit > 10):
        return 2
    return 1


def build_serper_search_payload(
    request: SearchRequest,
    options: SerperSearchOptions | None = None,
) -> tuple[str, dict[str, Any]]:
    """Build ``(endpoint_url, json_payload)`` for a Serper.dev search request."""
    search_type: SerperSearchType = options.search_type if options is not None else "search"
    endpoint = serper_search_endpoint(search_type)
    payload: dict[str, Any] = {"q": request.query, "num": request.limit}

    gl = _resolve_gl(request, options)
    hl = _resolve_hl(request, options)
    if gl is not None:
        payload["gl"] = gl
    if hl is not None:
        payload["hl"] = hl
    if options is not None:
        for field in _OPTIONAL_SEARCH_FIELDS:
            value = getattr(options, field)
            if value is not None:
                payload[field] = value
    return endpoint, payload


def build_serper_scrape_payload(
    request: FetchRequest,
    options: SerperFetchOptions | None = None,
) -> dict[str, Any]:
    """Build the JSON payload for a Serper.dev webpage scrape request."""
    include_markdown = options.include_markdown if options is not None else True
    payload: dict[str, Any] = {
        "url": str(request.url),
        "includeMarkdown": include_markdown,
    }
    if options is None:
        return payload
    for attr, wire_key in (
        ("include_links", "includeLinks"),
        ("include_images", "includeImages"),
        ("include_videos", "includeVideos"),
    ):
        value = getattr(options, attr)
        if value is not None:
            payload[wire_key] = value
    return payload


def normalize_serper_search_response(
    payload: Mapping[str, Any],
    *,
    search_type: SerperSearchType,
    query: str,
) -> tuple[list[SearchResult], dict[str, Any], int | None]:
    """Normalize a Serper.dev search response across all nine verticals.

    Returns ``(results, provider_metadata, credits_used)``.
    """
    _ = query
    if search_type not in _VERTICAL_LIST_KEYS:
        raise ValueError(f"unsupported Serper search_type: {search_type!r}")
    list_key = _VERTICAL_LIST_KEYS[search_type]
    raw_items = payload.get(list_key)
    results: list[SearchResult] = []
    if isinstance(raw_items, list):
        for item in raw_items:
            normalized = _normalize_search_item(item, search_type=search_type)
            if normalized is not None:
                results.append(normalized)

    provider_metadata: dict[str, Any] = {"search_type": search_type}
    for key in _TOP_LEVEL_METADATA_KEYS:
        value = payload.get(key)
        if value is not None:
            provider_metadata[key] = value
    return results, provider_metadata, _extract_credits(payload)


def normalize_serper_scrape_response(
    payload: Mapping[str, Any],
    *,
    requested_url: str,
) -> tuple[str, str | None, dict[str, Any], int | None]:
    """Normalize a Serper.dev scrape response into ``(content, title, metadata, credits)``."""
    _ = requested_url
    content = _pick_scrape_content(payload)
    raw_meta = payload.get("metadata")
    raw_title = raw_meta.get("title") if isinstance(raw_meta, Mapping) else None
    title = _non_empty_str(raw_title)

    metadata: dict[str, Any] = {}
    for key in _SCRAPE_METADATA_KEYS:
        value = payload.get(key)
        if value is not None:
            metadata[key] = dict(value) if isinstance(value, Mapping) else value
    return content, title, metadata, _extract_credits(payload)


def _resolve_gl(request: SearchRequest, options: SerperSearchOptions | None) -> str | None:
    if options is not None and options.gl is not None:
        return options.gl.lower()
    if request.country_code is not None:
        return request.country_code.lower()
    return None


def _resolve_hl(request: SearchRequest, options: SerperSearchOptions | None) -> str | None:
    if options is not None and options.hl is not None:
        return options.hl
    return request.language


def _extract_credits(payload: Mapping[str, Any]) -> int | None:
    raw = payload.get("credits")
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        return None
    return raw


def _non_empty_str(value: object) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return None


def _valid_http_url(value: object) -> str | None:
    text = _non_empty_str(value)
    if text is None:
        return None
    try:
        _HTTP_URL_ADAPTER.validate_python(text)
    except ValidationError:
        return None
    return text


def _place_canonical_url(item: Mapping[str, Any]) -> str | None:
    place_id = _non_empty_str(item.get("placeId"))
    if place_id is not None:
        return f"https://www.google.com/maps/place/?q=place_id:{quote(place_id, safe='')}"
    raw_cid = item.get("cid")
    cid = (
        str(raw_cid)
        if isinstance(raw_cid, int) and not isinstance(raw_cid, bool)
        else _non_empty_str(raw_cid)
    )
    if cid is not None:
        return f"https://maps.google.com/?cid={quote(cid, safe='')}"
    return None


def _resolve_item_url(item: Mapping[str, Any], search_type: SerperSearchType) -> str | None:
    if search_type in ("places", "maps"):
        return (
            _valid_http_url(item.get("website"))
            or _valid_http_url(item.get("link"))
            or _place_canonical_url(item)
        )
    if search_type == "images":
        return _valid_http_url(item.get("link")) or _valid_http_url(item.get("imageUrl"))
    if search_type in ("scholar", "patents"):
        return _valid_http_url(item.get("link")) or _valid_http_url(item.get("pdfUrl"))
    return _valid_http_url(item.get("link"))


def _resolve_snippet(item: Mapping[str, Any], search_type: SerperSearchType) -> str:
    direct = _non_empty_str(item.get("snippet")) or _non_empty_str(item.get("description"))
    if direct is not None:
        return direct
    if search_type in ("places", "maps"):
        parts = [
            part
            for part in (_non_empty_str(item.get("category")), _non_empty_str(item.get("address")))
            if part is not None
        ]
        return " — ".join(parts)
    return ""


def _extract_result_metadata(item: Mapping[str, Any]) -> dict[str, Any]:
    metadata: dict[str, Any] = {}
    for key in _RESULT_METADATA_KEYS:
        value = item.get(key)
        if value is None:
            continue
        if key in _URL_METADATA_KEYS:
            value = _valid_http_url(value)
            if value is None:
                continue
        metadata[key] = value
    return metadata


def _normalize_search_item(
    item: object,
    *,
    search_type: SerperSearchType,
) -> SearchResult | None:
    if not isinstance(item, Mapping):
        return None
    url = _resolve_item_url(item, search_type)
    if url is None:
        return None
    title = _non_empty_str(item.get("title")) or ""
    source = _non_empty_str(item.get("source")) or _non_empty_str(item.get("channel"))
    metadata = _extract_result_metadata(item)
    try:
        return SearchResult(
            title=title,
            url=cast(Any, url),
            snippet=_resolve_snippet(item, search_type),
            published_at=parse_iso_datetime(item.get("date")),
            source=source,
            metadata=metadata,
        )
    except ValidationError:
        return None


def _pick_scrape_content(payload: Mapping[str, Any]) -> str:
    markdown = payload.get("markdown")
    if isinstance(markdown, str) and markdown.strip():
        return markdown
    text = payload.get("text")
    if isinstance(text, str) and text.strip():
        return text
    return ""
