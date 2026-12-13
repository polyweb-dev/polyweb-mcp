"""Transport-neutral trace payload helpers shared by the API and the MCP tools.

These helpers are pure projections between the request/response contracts and
the root-span attributes the exporter turns into the Activity summary. They live
in infrastructure rather than in a router module, so both transports record the
same summary shape and neither transport imports the other.

The root span is the summary source: operation, provider, input text, result
count, partial flag, and the tagged output payload the trace read API serves
back. Child spans keep their own low-cardinality attributes.
"""

from typing import Any

from polyweb.infrastructure.observability import (
    NO_OP_OBSERVABILITY,
    ObservabilityRuntime,
    OtelObservability,
    _payload_capture_allowed,
    error_type_of,
    scrubbed_json_dumps,
)
from polyweb.models.cache import CacheMode, ResponseCacheInfo
from polyweb.models.contracts import (
    FetchRequest,
    FetchResponse,
    SearchRequest,
    SearchResponse,
    SearchResult,
)
from polyweb.models.observability import (
    TraceAttribute,
    TraceOperation,
    TraceSearchResult,
    sanitize_cache_code,
)


def _operation_name(request: SearchRequest | FetchRequest) -> TraceOperation:
    """Return the trace operation for a provider-querying request."""

    return TraceOperation.SEARCH if isinstance(request, SearchRequest) else TraceOperation.FETCH


def _request_attributes(request: SearchRequest | FetchRequest) -> dict[str, Any]:
    """Provider-neutral request shape for backend/route span attributes."""

    attributes: dict[str, Any] = {
        TraceAttribute.OPERATION: _operation_name(request).value,
        TraceAttribute.ROUTING_MODE: request.routing.mode.value,
    }
    attributes[TraceAttribute.REQUEST_LIMIT] = (
        request.limit if isinstance(request, SearchRequest) else request.max_chars
    )
    return attributes


def _search_results_payload(response: SearchResponse) -> list[TraceSearchResult]:
    """Normalized results out, in the one shape the trace read API serves."""

    return [
        TraceSearchResult.model_validate(_search_result_trace_item(result))
        for result in response.results
    ]


def _annotate_root_error(observability: ObservabilityRuntime, error: BaseException) -> None:
    """Mark the root span as failed with a low-cardinality error type.

    FastAPI turns an unhandled handler failure into a response inside the app, so
    the root span would otherwise look successful; annotating the error keeps
    the Activity row honest (and the failing child keeps the sanitized exception
    event). The exception message and stack trace are deliberately not attached:
    either can embed a query, a provider response body, or a credential, and
    traces are persisted.
    """

    observability.annotate_root(
        {
            TraceAttribute.ERROR_TYPE: error_type_of(error),
        }
    )


def _cache_mode_value(source: object) -> str | None:
    mode = getattr(source, "cache_mode", None)
    return mode.value if isinstance(mode, CacheMode) else None


def _cache_ttl_remaining_seconds(cache: ResponseCacheInfo) -> int | None:
    if not cache.cached or cache.ttl_seconds is None:
        return None
    return max(0, cache.ttl_seconds - (cache.age_seconds or 0))


def _annotate_cache_miss_root(
    observability: ObservabilityRuntime,
    request: SearchRequest | FetchRequest,
    error: BaseException,
    *,
    cache_hit_tier: str,
) -> None:
    """Annotate the root span on a cache-only miss (error type, cache tier, and input)."""

    attributes: dict[str, object] = {
        TraceAttribute.OPERATION: _operation_name(request).value,
        TraceAttribute.ERROR_TYPE: error_type_of(error),
        TraceAttribute.CACHE_HIT_TIER: cache_hit_tier,
    }
    if (mode := _cache_mode_value(request) or _cache_mode_value(error)) is not None:
        attributes[TraceAttribute.CACHE_MODE] = mode
    if (reason := sanitize_cache_code(getattr(error, "reason", None))) is not None:
        attributes[TraceAttribute.CACHE_BYPASS_REASON] = reason
    if (
        _should_project_payload(observability)
        and cache_hit_tier != "bypass"
        and not (isinstance(request, FetchRequest) and request.zero_data_retention)
    ):
        if isinstance(request, SearchRequest):
            attributes[TraceAttribute.REQUEST_QUERY] = request.query
        else:
            attributes[TraceAttribute.REQUEST_URL] = str(request.url)
    observability.annotate_root(attributes)


def _annotate_root(
    observability: ObservabilityRuntime,
    request: SearchRequest | FetchRequest,
    response: SearchResponse | FetchResponse,
) -> None:
    """Project the request/response onto the root span (the exporter's summary).

    Root attributes are the single source of the Activity summary row: the
    operation, provider, input text, result count, partial flag, and the tagged
    output payload the trace read API serves back.
    """

    if isinstance(request, SearchRequest) and isinstance(response, SearchResponse):
        _annotate_search_root(observability, request, response)
    elif isinstance(request, FetchRequest) and isinstance(response, FetchResponse):
        _annotate_fetch_root(observability, request, response)


def _should_project_payload(observability: ObservabilityRuntime) -> bool:
    """Return whether ``observability`` will retain content attributes."""

    if observability is NO_OP_OBSERVABILITY:
        return False
    if isinstance(observability, OtelObservability):
        return _payload_capture_allowed()
    return True


def _cache_root_attributes(
    response: SearchResponse | FetchResponse,
    request: SearchRequest | FetchRequest | None = None,
) -> dict[str, object]:
    """Extract low-cardinality cache metadata attributes from a response."""

    cache = response.cache
    if cache is None:
        return {}
    raw: dict[str, object | None] = {
        TraceAttribute.CACHE_HIT_TIER: cache.tier.value,
        TraceAttribute.CACHE_CACHED_AT: cache.cached_at.isoformat() if cache.cached_at else None,
        TraceAttribute.CACHE_AGE_SECONDS: cache.age_seconds,
        TraceAttribute.CACHE_CATEGORY: cache.category.value if cache.category else None,
        TraceAttribute.CACHE_SAVINGS_USD: (
            str(cache.estimated_savings_usd) if cache.estimated_savings_usd is not None else None
        ),
        TraceAttribute.CACHE_SIMILARITY: cache.similarity,
        TraceAttribute.CACHE_BYPASS_REASON: sanitize_cache_code(cache.bypass_reason),
        TraceAttribute.CACHE_MODE: _cache_mode_value(cache) or _cache_mode_value(request),
        TraceAttribute.CACHE_TTL_REMAINING_SECONDS: _cache_ttl_remaining_seconds(cache),
        TraceAttribute.CACHE_SOURCE_PROVIDER: (
            sanitize_cache_code(response.provider) if cache.cached else None
        ),
    }
    return {key: value for key, value in raw.items() if value is not None}


def _cache_output_fields(
    cache: ResponseCacheInfo | None,
    *,
    request: SearchRequest | FetchRequest | None = None,
    provider: str | None = None,
) -> dict[str, object]:
    """Return omit-None cache provenance fields for a tagged trace output payload."""

    if cache is None:
        return {}
    raw: dict[str, object | None] = {
        "cache_hit_tier": cache.tier.value,
        "cached_at": cache.cached_at.isoformat() if cache.cached_at else None,
        "cache_age_seconds": cache.age_seconds,
        "cache_category": cache.category.value if cache.category else None,
        "cache_bypass_reason": sanitize_cache_code(cache.bypass_reason),
        "cache_mode": _cache_mode_value(cache) or _cache_mode_value(request),
        "cache_ttl_remaining_seconds": _cache_ttl_remaining_seconds(cache),
        "cache_source_provider": sanitize_cache_code(provider) if cache.cached else None,
        "cache_similarity": cache.similarity,
    }
    return {key: value for key, value in raw.items() if value is not None}


def _search_result_trace_item(result: SearchResult) -> dict[str, object]:
    """Serialize one search result (including per-item cache provenance) for trace output."""

    item: dict[str, object] = {
        "title": result.title,
        "url": str(result.url),
        "snippet": result.snippet,
        "source": result.source,
        "score": result.score,
    }
    cache = result.cache
    if cache is not None:
        item["cached"] = cache.cached
        if cache.tier is not None:
            item["cache_tier"] = cache.tier.value
        if cache.cached_at is not None:
            item["cached_at"] = cache.cached_at.isoformat()
        if cache.age_seconds is not None:
            item["cache_age_seconds"] = cache.age_seconds
    return item


def _annotate_search_root(
    observability: ObservabilityRuntime, request: SearchRequest, response: SearchResponse
) -> None:
    """Annotate the root span of a search request."""

    attributes: dict[str, object] = {
        TraceAttribute.OPERATION: TraceOperation.SEARCH.value,
        TraceAttribute.PROVIDER: response.provider,
        TraceAttribute.REQUEST_LIMIT: request.limit,
        TraceAttribute.RESPONSE_RESULT_COUNT: len(response.results),
        TraceAttribute.RESPONSE_PARTIAL: any(item.error for item in response.waterfall),
        **_cache_root_attributes(response, request),
    }
    if _should_project_payload(observability):
        output_dict: dict[str, object] = {
            "kind": "search_results",
            "query": response.query,
            "results": [_search_result_trace_item(result) for result in response.results],
            **_cache_output_fields(response.cache, request=request, provider=response.provider),
        }
        attributes[TraceAttribute.REQUEST_QUERY] = request.query
        attributes[TraceAttribute.RESPONSE_OUTPUT_JSON] = scrubbed_json_dumps(output_dict)
    observability.annotate_root(attributes)


def _annotate_fetch_root(
    observability: ObservabilityRuntime, request: FetchRequest, response: FetchResponse
) -> None:
    """Annotate the root span of a fetch request."""

    attributes: dict[str, object] = {
        TraceAttribute.OPERATION: TraceOperation.FETCH.value,
        TraceAttribute.PROVIDER: response.provider,
        TraceAttribute.REQUEST_LIMIT: request.max_chars,
        TraceAttribute.RESPONSE_RESULT_COUNT: 1,
        TraceAttribute.RESPONSE_PARTIAL: False,
        **_cache_root_attributes(response, request),
    }
    if _should_project_payload(observability):
        document = response.document
        output_dict: dict[str, object] = {
            "kind": "fetch_document",
            "url": str(document.url),
            "title": document.title,
            "content": document.content,
            "content_length": len(document.content),
            "truncated": bool(document.metadata.get("truncated")),
            **_cache_output_fields(response.cache, request=request, provider=response.provider),
        }
        attributes[TraceAttribute.REQUEST_URL] = str(request.url)
        attributes[TraceAttribute.RESPONSE_OUTPUT_JSON] = scrubbed_json_dumps(output_dict)
    observability.annotate_root(attributes)


__all__ = [
    "_annotate_cache_miss_root",
    "_annotate_root",
    "_annotate_root_error",
    "_operation_name",
    "_request_attributes",
    "_search_results_payload",
]
