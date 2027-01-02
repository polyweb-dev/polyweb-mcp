"""Pure ScrapeCreators Search discovery dispatch and continuation-binding builder.

Resolves explicit ScrapeCreators Search requests across all 42 Search discovery
operations (40 GET routes + 2 JSON POST overflow fallbacks on
``/v1/facebook/adLibrary/search/ads`` and ``/v1/facebook/adLibrary/company/ads``).
Defaults explicit provider pins without ``providerOptions.scrapecreators`` to
Google SERP (``/v1/google/search``, pages 1-11). Performs zero I/O, never
auto-pages, and rejects unsupported filters fail-closed.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Final

from polyweb.adapters._scrapecreators_support import (
    SCRAPECREATORS_BASE_URL,
    ScrapeCreatorsWireRequest,
    build_wire_request,
    encode_wire_query_value,
)
from polyweb.models.contracts import SearchRequest
from polyweb.models.scrapecreators.descriptor import ScrapeCreatorsRouteDescriptor
from polyweb.models.scrapecreators.options import (
    ScrapeCreatorsSearchOptions,
    resolve_search_route,
)
from polyweb.models.scrapecreators.resolver import resolve_search_request_filters

__all__ = [
    "build_scrapecreators_search_request",
    "compute_search_continuation_binding",
    "verify_search_continuation_binding",
]

_PROVIDER_ID: Final[str] = "scrapecreators"
_OPTION_FIELD_ORDER: Final[tuple[str, ...]] = tuple(
    name
    for name in ScrapeCreatorsSearchOptions.model_fields
    if name not in {"platform", "resource"}
)


def _validate_request_flags(request: SearchRequest) -> None:
    if request.mode is not None:
        raise ValueError("ScrapeCreators Search does not support mode")
    if request.extra_bundles > 0:
        raise ValueError("ScrapeCreators Search does not support extra_bundles")
    if request.domains:
        raise ValueError("ScrapeCreators Search does not support domains filtering")


def _clean_hashtag(raw: str) -> str:
    cleaned = raw.strip().lstrip("#").strip()
    if not cleaned:
        raise ValueError("hashtag query must not be blank")
    return cleaned


def _clean_handle(raw: str, route_id: str) -> str:
    cleaned = raw.strip().lstrip("@").strip()
    if not cleaned or "/" in cleaned or "://" in cleaned:
        raise ValueError(f"invalid handle for route {route_id!r}")
    return cleaned


def _clean_subreddit(raw: str) -> str:
    text = raw.strip()
    if "://" in text:
        raise ValueError("subreddit must be a subreddit name, not a URL")
    lower = text.lower()
    if lower.startswith("/r/"):
        text = text[3:]
    elif lower.startswith("r/"):
        text = text[2:]
    text = text.strip("/")
    if not text or "/" in text:
        raise ValueError("subreddit must be a valid subreddit name")
    return text


def _option_map(options: ScrapeCreatorsSearchOptions | None) -> dict[str, object]:
    if options is None:
        return {}
    return {
        name: value for name in _OPTION_FIELD_ORDER if (value := getattr(options, name)) is not None
    }


def _normalize_option_value(
    descriptor: ScrapeCreatorsRouteDescriptor, opt_name: str, raw_val: object
) -> object:
    if opt_name == "handle" and isinstance(raw_val, str):
        return _clean_handle(raw_val, descriptor.route_id)
    if opt_name == "subreddit" and isinstance(raw_val, str):
        return _clean_subreddit(raw_val)
    return raw_val


def _query_wire_entry(
    descriptor: ScrapeCreatorsRouteDescriptor,
    request: SearchRequest,
    effective: Mapping[str, object],
) -> tuple[str, str, object] | None:
    q_wire = descriptor.query_wire_param
    if q_wire is None:
        return None
    if descriptor.route_id == "tiktok.ad_library.search" and "advertiser_name" in effective:
        return None
    q_val = _clean_hashtag(request.query) if q_wire == "hashtag" else request.query
    return (q_wire, q_wire, q_val)


def compute_search_continuation_binding(
    descriptor: ScrapeCreatorsRouteDescriptor,
    wire_entries: Sequence[tuple[str, str, object]],
) -> str:
    """Return a deterministic opaque digest binding continuation to provider, route, and filters.

    Pagination parameters (``cursor``, ``page``, and the descriptor's cursor wire
    parameter) are excluded so page 1, GET continuations, and >8 KiB POST
    continuations for the same query and filter set share one binding while any
    change to provider, platform, resource, query, or filter produces a distinct
    binding.
    """
    cursor_wire = descriptor.cursor.wire_param if descriptor.cursor is not None else None
    bound_params = sorted(
        (wire_name, encode_wire_query_value(raw_val))
        for opt_name, wire_name, raw_val in wire_entries
        if opt_name not in {"cursor", "page"} and wire_name != cursor_wire
    )
    canonical = json.dumps(
        {
            "provider": _PROVIDER_ID,
            "route_id": descriptor.normalizer or descriptor.route_id,
            "params": bound_params,
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()[:32]


def build_scrapecreators_search_request(request: SearchRequest) -> ScrapeCreatorsWireRequest:
    """Resolve one ``SearchRequest`` into a single deterministic fixed-host wire request."""
    _validate_request_flags(request)
    options = request.provider_options.scrapecreators if request.provider_options else None
    descriptor = resolve_search_route(options)
    if descriptor.primitive != "search" or descriptor.exposure != "enabled":
        raise ValueError(f"route {descriptor.route_id!r} is not an enabled Search route")

    effective = resolve_search_request_filters(
        descriptor,
        _option_map(options),
        country_code=request.country_code,
        language=request.language,
    )
    wire_entries: list[tuple[str, str, object]] = []
    if (q_entry := _query_wire_entry(descriptor, request, effective)) is not None:
        wire_entries.append(q_entry)

    for opt_name in _OPTION_FIELD_ORDER:
        if opt_name not in effective:
            continue
        wire_name = descriptor.wire_param_for(opt_name)
        if wire_name is None:
            raise ValueError(f"option {opt_name!r} has no wire mapping on {descriptor.route_id!r}")
        normalized_val = _normalize_option_value(descriptor, opt_name, effective[opt_name])
        wire_entries.append((opt_name, wire_name, normalized_val))

    binding = compute_search_continuation_binding(descriptor, wire_entries)
    return build_wire_request(
        descriptor,
        tuple(wire_entries),
        canonical_target_url=f"{SCRAPECREATORS_BASE_URL}{descriptor.path}",
        option_values=effective,
        continuation_binding=binding,
    )


def verify_search_continuation_binding(request: SearchRequest, expected_binding: str) -> bool:
    """Return True iff ``request`` matches the provider, route, query, and filter binding."""
    if not expected_binding:
        return False
    return build_scrapecreators_search_request(request).continuation_binding == expected_binding
