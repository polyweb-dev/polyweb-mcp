"""Transport-neutral trace payload helpers shared by the API and the MCP tools.

These helpers are pure projections between the request/response contracts and
the root-span attributes the exporter turns into the Activity summary. They live
in infrastructure rather than in a router module, so both transports record the
same summary shape and neither transport imports the other.

The root span is the summary source: operation, provider, input text, result
count, partial flag, and the tagged output payload the trace read API serves
back. Child spans keep their own low-cardinality attributes.
"""

import re
from collections import Counter
from collections.abc import Sequence
from contextlib import suppress
from contextvars import ContextVar
from decimal import Decimal
from typing import Any

import httpx

from polyweb.infrastructure import observability as _obs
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
    CostSource,
    FetchRequest,
    FetchResponse,
    RoutingMode,
    SearchRequest,
    SearchResponse,
    SearchResult,
    UnitKind,
)
from polyweb.models.observability import (
    TraceAttribute,
    TraceOperation,
    TraceSearchResult,
    sanitize_cache_code,
)
from polyweb.models.provider_names import ProviderName

type _Billing = tuple[bool | None, str | None]
_INLINE_SECRET_RE = re.compile(
    r"(?i)(\b(?:api[_-]?key|authorization|password|secret|token)[=:])[^\s,;\"'\\]+"
    r"|Bearer\s+[^\s\"\\]+|pw_[\w-]{8,}|sk-[\w-]{12,}|sc_(?:live_|mock|test_)?[\w-]{12,}"
)
_PRE_CONNECT_HTTPX = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
_U = {"all_providers_failed", "execution_failed", "fetch_failed", "http_error", "timeout_error"}
_UNCERTAIN_BILLING = _U | {"invalid_response", "network_error", "provider_error", "scrape_timeout"}
type _RootBill = tuple[BaseException, bool | None] | None
_ROOT_BILLING: ContextVar[_RootBill] = ContextVar("polyweb_root_billing", default=None)


def _started() -> bool:
    return isinstance(root := _obs._ROOT_SPAN.get(), _obs._OtelSpan) and root._had_provider


def _request_is_zdr(request: SearchRequest | FetchRequest) -> bool:
    if isinstance(request, FetchRequest):
        fc = request.provider_options.firecrawl if request.provider_options else None
        return request.zero_data_retention or (fc is not None and fc.zero_data_retention is True)
    fc_s = request.provider_options.firecrawl if request.provider_options else None
    z = bool(fc_s and fc_s.scrape_options and fc_s.scrape_options.zero_data_retention)
    return z or bool(fc_s and fc_s.enterprise and "zdr" in fc_s.enterprise)


def _request_targets_scrapecreators(request: SearchRequest | FetchRequest) -> bool:
    sc_id = ProviderName.SCRAPECREATORS.value
    if sc_id in request.routing.providers:
        return True
    opts = request.provider_options
    return opts is not None and opts.scrapecreators is not None


def _request_disables_content_capture(request: SearchRequest | FetchRequest) -> bool:
    """Return whether trace/replay content capture must be disabled for ``request``."""
    return _request_is_zdr(request) or _request_targets_scrapecreators(request)


def _request_could_route_to_scrapecreators(request: SearchRequest | FetchRequest) -> bool:
    """Return whether ``request`` routing permits ScrapeCreators as a candidate."""
    if _request_targets_scrapecreators(request):
        return True
    routing = request.routing
    if routing.mode is RoutingMode.AUTO:
        return True
    if routing.mode is RoutingMode.PREFER and routing.allow_fallback:
        return True
    return bool(
        (getattr(request, "fanout", False) or routing.mode is RoutingMode.FANOUT)
        and not routing.providers
    )


def _response_targets_scrapecreators(response: SearchResponse | FetchResponse) -> bool:
    sc_id = ProviderName.SCRAPECREATORS.value
    if response.provider == sc_id:
        return True
    if isinstance(response, SearchResponse) and sc_id in response.participating_providers:
        return True
    return any(item.provider == sc_id for item in response.waterfall)


def _routing_attributes(request: SearchRequest | FetchRequest) -> dict[str, object]:
    ta, r = TraceAttribute, request.routing
    m, p = "fanout" if getattr(request, "fanout", False) else r.mode.value, list(r.providers)
    return {ta.ROUTING_MODE: m, ta.ROUTING_PROVIDERS: p, ta.ROUTING_FALLBACK: r.allow_fallback}


def _opt_attrs(req: SearchRequest | FetchRequest) -> dict[str, object]:
    ex = {"project_id", "query", "url", "routing", "zero_data_retention"}
    raw = req.model_dump(mode="json", exclude_none=True, exclude_defaults=True, exclude=ex)
    if not (c := _obs.trace_content_attributes(raw)):
        return {}
    s = _INLINE_SECRET_RE.sub(lambda m: f"{m.group(1) or ''}[REDACTED]", scrubbed_json_dumps(c))
    return {TraceAttribute.REQUEST_OPTIONS: s}


def _parse_detail_cost(raw: object) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    with suppress(ArithmeticError):
        parsed = Decimal(str(raw))
        if parsed.is_finite() and parsed >= 0:
            return parsed
    return None


def _detail_billing(details: dict[str, object]) -> _Billing | None:
    raw_cost = (
        details["actual_usd"] if details.get("actual_usd") is not None else details.get("cost_usd")
    )
    cand = _parse_detail_cost(raw_cost)
    if (cand and cand > 0) or details.get("charged_document"):
        return True, None if cand is None else str(cand)
    if details.get("origin") == "local":
        return False, "0"
    return None


def _is_uncertain_transport(error: BaseException, pe: object, status: object) -> bool:
    if status == 408 or (type(status) is int and status >= 500):
        return True
    cause = error.__cause__
    return (
        pe is None
        and isinstance(cause, httpx.HTTPError)
        and not isinstance(cause, _PRE_CONNECT_HTTPX)
    )


def _status_billing(error: BaseException, pe: object, code: str) -> _Billing:
    st = getattr(pe if pe is not None else error, "status_code", None)
    if _is_uncertain_transport(error, pe, st):
        return None, None
    ok_st = type(st) is int and st in {400, 401, 402, 403, 422, 429}
    if code not in _UNCERTAIN_BILLING and (code in _obs._ALLOWLISTED_ERROR_CATEGORIES or ok_st):
        return False, "0"
    return (False, "0") if ok_st and code in ("http_error", "provider_error") else (None, None)


def _failure_billing(error: BaseException) -> _Billing:
    if getattr(error, "has_wire_billed", False):
        wb = b if isinstance(b := getattr(error, "billed", None), bool) else None
        return wb, "0" if wb is False else None
    pe, code = getattr(error, "error", None), error_type_of(error)
    if (
        isinstance(raw_d := getattr(pe, "details", None), dict)
        and (detail := _detail_billing(raw_d)) is not None
    ):
        return detail
    if code == "queue_expired":
        m = str(error).lower()
        return (None, None) if "before" not in m and ("during" in m or _started()) else (False, "0")
    return _status_billing(error, pe, code)


def resolve_failure_billed(error: BaseException) -> bool | None:
    pair = _ROOT_BILLING.get()
    return pair[1] if pair is not None and pair[0] is error else _failure_billing(error)[0]


def _aggregate_failure_billing(items: Sequence[_Billing]) -> _Billing:
    if any(b is True for b, _ in items):
        if not all(b is False or (b is True and c is not None) for b, c in items):
            return True, None
        return True, str(sum((Decimal(c) for b, c in items if b and c is not None), Decimal("0")))
    return (False, "0") if items and all(b is False for b, _ in items) else (None, None)


def _error_targets_scrapecreators(error: BaseException) -> bool:
    sc_id = ProviderName.SCRAPECREATORS.value
    if _obs.provider_of_error(error) == sc_id:
        return True
    for attr in ("failures", "errors", "attempts"):
        items = getattr(error, attr, None)
        if (
            isinstance(items, Sequence)
            and not isinstance(items, (str, bytes))
            and any(
                getattr(item, "provider", None) == sc_id
                or (isinstance(item, BaseException) and _obs.provider_of_error(item) == sc_id)
                for item in items
            )
        ):
            return True
    return False


def _error_is_pending_metering(error: BaseException) -> bool:
    pe = getattr(error, "error", None)
    if getattr(pe, "provider", None) != ProviderName.SCRAPECREATORS.value:
        return False
    details = getattr(pe, "details", None)
    if not isinstance(details, dict):
        return False
    return bool(
        details.get("billing_gap") in {"missing", "malformed"}
        or details.get("dispatch_phase") == "post_send"
    )


def _response_is_pending_metering(resp: SearchResponse | FetchResponse) -> bool:
    if resp.provider != ProviderName.SCRAPECREATORS.value:
        return False
    gap = resp.usage_gap
    if isinstance(gap, dict) and gap.get("reason") in {
        "missing-credits-charged",
        "malformed-credits-charged",
    }:
        return True
    meta = resp.usage.metadata if resp.usage is not None else None
    return isinstance(meta, dict) and (
        meta.get("pending_settlement") is True or meta.get("metering_gap") is True
    )


def _retry_count_of_waterfall(wf: Sequence[Any]) -> int:
    counts = Counter(item.provider for item in wf if getattr(item, "provider", None))
    return sum(count - 1 for count in counts.values() if count > 1)


def _usage_billing_attributes(resp: SearchResponse | FetchResponse) -> dict[str, object]:
    usage = resp.usage
    if usage is None:
        return {}
    ta = TraceAttribute
    out: dict[str, object] = {ta.NATIVE_UNITS: str(usage.units)}
    if usage.unit_kind is not None:
        out[ta.UNIT_KIND] = usage.unit_kind.value
    if usage.cost_source is not None:
        out[ta.COST_ESTIMATED] = usage.cost_source is CostSource.ESTIMATED
    if usage.cost_usd is not None:
        out[ta.BILLED] = usage.cost_usd > 0
        out[ta.COST_USD] = str(usage.cost_usd)
    elif usage.unit_kind is UnitKind.CREDIT:
        out[ta.BILLED] = usage.units > 0
    return out


def _response_billing_attributes(resp: SearchResponse | FetchResponse) -> dict[str, object]:
    ta = TraceAttribute
    retries = _retry_count_of_waterfall(resp.waterfall)
    extra: dict[str, object] = {ta.RETRY_COUNT: retries} if retries > 0 else {}
    if _response_is_pending_metering(resp):
        return {**extra, ta.PENDING_METERING: True}
    if resp.cache and resp.cache.cached:
        cached_attrs: dict[str, object] = {**extra, ta.BILLED: False, ta.COST_USD: "0"}
        if resp.usage is not None and resp.usage.unit_kind is not None:
            cached_attrs[ta.NATIVE_UNITS] = str(resp.usage.units)
            cached_attrs[ta.UNIT_KIND] = resp.usage.unit_kind.value
        return cached_attrs
    wf = resp.waterfall
    known = [i.cost_usd for i in wf if i.cost_usd is not None]
    if known and all(i.cost_usd is not None or not i.is_billable_attempt for i in wf):
        base: dict[str, object] = {
            **extra,
            ta.BILLED: (t := sum(known, Decimal("0"))) > 0,
            ta.COST_USD: str(t),
        }
        usage_attrs = _usage_billing_attributes(resp)
        for key in (ta.NATIVE_UNITS, ta.UNIT_KIND, ta.COST_ESTIMATED):
            if key in usage_attrs:
                base[key] = usage_attrs[key]
        return base
    if any(c > 0 for c in known) or any(i.billed is True for i in wf):
        return {**extra, ta.BILLED: True}
    return {**extra, **_usage_billing_attributes(resp)}


def _operation_name(request: SearchRequest | FetchRequest) -> TraceOperation:
    """Return the trace operation for a provider-querying request."""

    return TraceOperation.SEARCH if isinstance(request, SearchRequest) else TraceOperation.FETCH


def _request_attributes(request: SearchRequest | FetchRequest) -> dict[str, Any]:
    """Provider-neutral request shape for backend/route span attributes."""

    attributes: dict[str, Any] = {
        TraceAttribute.OPERATION: _operation_name(request).value,
        **_routing_attributes(request),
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


def _annotate_root_error(
    observability: ObservabilityRuntime | None,
    error: BaseException,
    *,
    request: SearchRequest | FetchRequest | None = None,
    provider: str | None = None,
    billing: _Billing | None = None,
) -> None:
    """Mark the root span as failed with a low-cardinality error type.

    FastAPI turns an unhandled handler failure into a response inside the app, so
    the root span would otherwise look successful; annotating the error keeps
    the Activity row honest (and the failing child keeps the sanitized exception
    event). The exception message and stack trace are deliberately not attached:
    either can embed a query, a provider response body, or a credential, and
    traces are persisted.
    """

    obs = _obs.current_observability() if observability is None else observability
    root = _obs._ROOT_SPAN.get()
    if isinstance(obs, OtelObservability) and isinstance(root, _obs._OtelSpan):
        if root._error_annotated:
            return
        root._error_annotated = True
    ta, provs = TraceAttribute, request.routing.providers if request else ()
    prov = _obs.provider_of_error(error) or provider or (provs[0] if len(provs) == 1 else None)
    b, cost = _failure_billing(error) if billing is None else billing
    prev = _ROOT_BILLING.get()
    if billing is not None or prev is None or prev[0] is not error:
        _ROOT_BILLING.set((error, b))
    sc_error = (
        prov == ProviderName.SCRAPECREATORS.value
        or _error_targets_scrapecreators(error)
        or (request is not None and _request_disables_content_capture(request))
    )
    if sc_error:
        _obs.suppress_payload_capture()
    raw: dict[str, object] = {ta.ERROR_TYPE: error_type_of(error), ta.PROVIDER: prov, ta.BILLED: b}
    raw[ta.ERROR_REASON], raw[ta.COST_USD] = _obs.error_reason_of(error, provider=prov), cost
    if _error_is_pending_metering(error):
        raw[ta.PENDING_METERING] = True
    attrs: dict[str, object] = {k: v for k, v in raw.items() if v is not None}
    if request is not None:
        attrs.update(_request_attributes(request))
        if _should_project_payload(obs) and not sc_error:
            s = isinstance(request, SearchRequest)
            k, v = (ta.REQUEST_QUERY, request.query) if s else (ta.REQUEST_URL, str(request.url))
            attrs.update({k: v, **_opt_attrs(request)})
    obs.annotate_root(attrs)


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

    pinned = request.routing.providers[0] if len(request.routing.providers) == 1 else None
    attributes: dict[str, object] = {
        TraceAttribute.OPERATION: _operation_name(request).value,
        **_routing_attributes(request),
        TraceAttribute.ERROR_TYPE: error_type_of(error),
        TraceAttribute.ERROR_REASON: _obs.error_reason_of(error, provider=pinned) or "Cache miss",
        TraceAttribute.CACHE_HIT_TIER: cache_hit_tier,
        TraceAttribute.BILLED: False,
        TraceAttribute.COST_USD: "0",
        **({TraceAttribute.PROVIDER: pinned} if pinned is not None else {}),
    }
    if (mode := _cache_mode_value(request) or _cache_mode_value(error)) is not None:
        attributes[TraceAttribute.CACHE_MODE] = mode
    if (reason := sanitize_cache_code(getattr(error, "reason", None))) is not None:
        attributes[TraceAttribute.CACHE_BYPASS_REASON] = reason
    if _request_disables_content_capture(request):
        _obs.suppress_payload_capture()
    if (
        _should_project_payload(observability)
        and cache_hit_tier != "bypass"
        and not _request_disables_content_capture(request)
    ):
        if isinstance(request, SearchRequest):
            attributes[TraceAttribute.REQUEST_QUERY] = request.query
        else:
            attributes[TraceAttribute.REQUEST_URL] = str(request.url)
        attributes.update(_opt_attrs(request))
    observability.annotate_root(attributes)
    _ROOT_BILLING.set((error, False))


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
        TraceAttribute.CACHE_ORIGIN: cache.origin.value if cache.origin else None,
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
        "cache_origin": cache.origin.value if cache.origin else None,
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
        **_routing_attributes(request),
        TraceAttribute.PROVIDER: response.provider,
        TraceAttribute.REQUEST_LIMIT: request.limit,
        TraceAttribute.RESPONSE_RESULT_COUNT: len(response.results),
        TraceAttribute.RESPONSE_PARTIAL: any(item.error for item in response.waterfall),
        **_cache_root_attributes(response, request),
        **_response_billing_attributes(response),
    }
    suppress = _request_disables_content_capture(request) or _response_targets_scrapecreators(
        response
    )
    if suppress:
        _obs.suppress_payload_capture()
    if _should_project_payload(observability) and not suppress:
        output_dict: dict[str, object] = {
            "kind": "search_results",
            "query": response.query,
            "results": [_search_result_trace_item(result) for result in response.results],
            **_cache_output_fields(response.cache, request=request, provider=response.provider),
        }
        attributes[TraceAttribute.REQUEST_QUERY] = request.query
        attributes[TraceAttribute.RESPONSE_OUTPUT_JSON] = scrubbed_json_dumps(output_dict)
        attributes.update(_opt_attrs(request))
    observability.annotate_root(attributes)


def _annotate_fetch_root(
    observability: ObservabilityRuntime, request: FetchRequest, response: FetchResponse
) -> None:
    """Annotate the root span of a fetch request."""

    attributes: dict[str, object] = {
        TraceAttribute.OPERATION: TraceOperation.FETCH.value,
        **_routing_attributes(request),
        TraceAttribute.PROVIDER: response.provider,
        TraceAttribute.REQUEST_LIMIT: request.max_chars,
        TraceAttribute.RESPONSE_RESULT_COUNT: 1,
        TraceAttribute.RESPONSE_PARTIAL: any(item.error for item in response.waterfall),
        **_cache_root_attributes(response, request),
        **_response_billing_attributes(response),
    }
    suppress = _request_disables_content_capture(request) or _response_targets_scrapecreators(
        response
    )
    if suppress:
        _obs.suppress_payload_capture()
    if _should_project_payload(observability) and not suppress:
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
        attributes.update(_opt_attrs(request))
    observability.annotate_root(attributes)


__all__ = [
    "_annotate_cache_miss_root",
    "_annotate_root",
    "_annotate_root_error",
    "_operation_name",
    "_request_attributes",
    "_request_could_route_to_scrapecreators",
    "_request_disables_content_capture",
    "_response_targets_scrapecreators",
    "_search_results_payload",
    "resolve_failure_billed",
]
