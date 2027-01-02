"""Pure cache response quality gates, deep-copy slicing, and typed provenance stamping."""

from __future__ import annotations

import copy
import math
from datetime import UTC, datetime
from decimal import Decimal
from typing import Final, Literal

from polyweb.infrastructure.cache_scrubber import (
    detect_sensitive_items,
    detect_sensitive_text,
    detect_sensitive_url,
    detect_soft_block_content,
)
from polyweb.models.cache import (
    CacheHitTier,
    CacheMode,
    CacheOrigin,
    CacheVolatilityTier,
    ItemCacheInfo,
    ResponseCacheInfo,
    compute_age_seconds,
)
from polyweb.models.contracts import (
    FetchResponse,
    SearchResponse,
    SearchResult,
    UsageEvent,
    UsageStatus,
)
from polyweb.services.scrapecreators_cache import is_validated_structured_scrapecreators_response

type _CacheOperation = Literal["search", "fetch"]

_MAX_FETCH_SENSITIVITY_SCAN_CHARS: Final[int] = 65_536
_NON_HIT_TIERS: Final[frozenset[CacheHitTier]] = frozenset({CacheHitTier.MISS, CacheHitTier.BYPASS})
_OPERATION_HIT_TIERS: Final[dict[_CacheOperation, frozenset[CacheHitTier]]] = {
    "search": frozenset(
        {CacheHitTier.EXACT, CacheHitTier.SEMANTIC, CacheHitTier.BM25, CacheHitTier.HYBRID}
    ),
    "fetch": frozenset({CacheHitTier.URL, CacheHitTier.UPSTREAM}),
}


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _validate_int_bound(value: int, *, name: str, minimum: int | None = None) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an integer")
    if minimum is not None and value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")


def _validate_finite_float(
    value: float | None,
    *,
    name: str,
    minimum: float,
    maximum: float | None = None,
) -> None:
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a real number")
    if not math.isfinite(value) or value < minimum:
        raise ValueError(f"{name} must be finite and >= {minimum}")
    if maximum is not None and value > maximum:
        raise ValueError(f"{name} must be <= {maximum}")


def _ttl_and_usage_ok(usage: UsageEvent | None, ttl_seconds: int | None) -> bool:
    if ttl_seconds is not None:
        _validate_int_bound(ttl_seconds, name="ttl_seconds")
    return (ttl_seconds is None or ttl_seconds > 0) and (
        usage is None or usage.status != UsageStatus.FAILURE
    )


def _search_item_cacheable(item: SearchResult, *, structured_search: bool = False) -> bool:
    if (
        detect_sensitive_url(str(item.url)) is not None
        or detect_sensitive_items((item.title, item.snippet)) is not None
    ):
        return False
    if item.snippet.strip():
        return (
            detect_soft_block_content(
                item.snippet, title=item.title, structured_search=structured_search
            )
            is None
        )
    return (
        detect_soft_block_content(item.title, title=None, structured_search=structured_search)
        is None
    )


def is_cacheable_search_response(
    response: SearchResponse, *, ttl_seconds: int | None = None
) -> bool:
    """Return whether ``response`` passes TTL, execution, sensitivity, and soft-block gates."""
    if not _ttl_and_usage_ok(response.usage, ttl_seconds) or not response.results:
        return False
    if response.waterfall and all(step.status != "success" for step in response.waterfall):
        return False
    structured_search = (
        response.provider == "serper" or is_validated_structured_scrapecreators_response(response)
    )
    return detect_sensitive_text(response.query) is None and all(
        _search_item_cacheable(item, structured_search=structured_search)
        for item in response.results
    )


def is_cacheable_fetch_response(response: FetchResponse, *, ttl_seconds: int | None = None) -> bool:
    """Return whether ``response`` passes TTL, execution, sensitivity, and soft-block gates.

    Per SEC-06, checks ``document.url`` via ``detect_sensitive_url`` and ``title``/``content`` via
    ``detect_sensitive_items`` so credentials/private hosts are blocked without rejecting emails.
    HTML soft-block heuristics are bypassed only for validated structured ScrapeCreators results.
    """
    document = response.document
    structured = is_validated_structured_scrapecreators_response(response)
    if (
        not _ttl_and_usage_ok(response.usage, ttl_seconds)
        or (response.waterfall and all(step.status != "success" for step in response.waterfall))
        or detect_soft_block_content(
            document.content, title=document.title, structured_search=structured
        )
        is not None
        or detect_sensitive_url(str(document.url)) is not None
    ):
        return False
    scanned_content = document.content[:_MAX_FETCH_SENSITIVITY_SCAN_CHARS]
    return detect_sensitive_items((document.title or "", scanned_content)) is None


def slice_search_response(response: SearchResponse, *, limit: int) -> SearchResponse:
    """Return a deep-copied ``SearchResponse`` sliced to ``limit`` results without mutation."""
    _validate_int_bound(limit, name="limit", minimum=1)
    sliced_results = [item.model_copy(deep=True) for item in response.results[:limit]]
    if response.cache is None:
        return response.model_copy(deep=True, update={"results": sliced_results})
    cached_count = sum(1 for item in sliced_results if item.cache is not None and item.cache.cached)
    live_count = len(sliced_results) - cached_count
    updated_cache = response.cache.model_copy(
        update={"cached_item_count": cached_count, "live_item_count": live_count}
    )
    return response.model_copy(
        deep=True, update={"results": sliced_results, "cache": updated_cache}
    )


def slice_fetch_response(response: FetchResponse, *, max_chars: int | None) -> FetchResponse:
    """Return a deep-copied ``FetchResponse`` truncated to ``max_chars`` when requested."""
    if max_chars is not None:
        _validate_int_bound(max_chars, name="max_chars", minimum=1)
    document = response.document
    if max_chars is None or len(document.content) <= max_chars:
        return response.model_copy(deep=True)
    truncated_metadata = copy.deepcopy(document.metadata)
    truncated_metadata["truncated"] = True
    sliced_document = document.model_copy(
        deep=True,
        update={"content": document.content[:max_chars], "metadata": truncated_metadata},
    )
    return response.model_copy(deep=True, update={"document": sliced_document})


def _validate_tier_and_mode(
    operation: _CacheOperation, cached: bool, tier: CacheHitTier, cache_mode: CacheMode | None
) -> tuple[CacheHitTier, CacheMode | None]:
    resolved_tier = CacheHitTier(tier)
    resolved_mode = CacheMode(cache_mode) if cache_mode is not None else None
    if resolved_mode == CacheMode.LIVE:
        if cached:
            raise ValueError("cache_mode='live' cannot stamp a cached hit")
        if resolved_tier != CacheHitTier.BYPASS:
            raise ValueError("cache_mode='live' requires tier='bypass'")
    if cached:
        if resolved_tier not in _OPERATION_HIT_TIERS[operation]:
            raise ValueError(f"cached=True requires a {operation} hit tier, got {resolved_tier!r}")
    elif resolved_tier not in _NON_HIT_TIERS:
        raise ValueError(f"cached=False requires 'miss' or 'bypass' tier, got {resolved_tier!r}")
    return resolved_tier, resolved_mode


def _validate_savings(estimated_savings_usd: Decimal | None) -> None:
    if estimated_savings_usd is None:
        return
    if not isinstance(estimated_savings_usd, Decimal):
        raise TypeError("estimated_savings_usd must be a Decimal")
    if not estimated_savings_usd.is_finite() or estimated_savings_usd < 0:
        raise ValueError("estimated_savings_usd must be finite and non-negative")


def _validate_numeric_provenance(
    *,
    ttl_seconds: int | None,
    estimated_savings_usd: Decimal | None,
    similarity: float | None,
    model_inference_ms: float | None,
) -> None:
    if ttl_seconds is not None:
        _validate_int_bound(ttl_seconds, name="ttl_seconds", minimum=0)
    _validate_savings(estimated_savings_usd)
    _validate_finite_float(similarity, name="similarity", minimum=0.0, maximum=1.0)
    _validate_finite_float(model_inference_ms, name="model_inference_ms", minimum=0.0)


def _resolve_bypass_reason(
    cached: bool, bypass_reason: str | None, cache_mode: CacheMode | None
) -> str | None:
    if cached:
        return None
    if bypass_reason is not None and (cleaned := bypass_reason.strip()):
        return cleaned
    return "cache_mode_live" if cache_mode == CacheMode.LIVE else None


def _resolve_origin(
    cached: bool, tier: CacheHitTier, origin: CacheOrigin | None
) -> CacheOrigin | None:
    if not cached:
        return None
    resolved = (
        CacheOrigin(origin)
        if origin is not None
        else (CacheOrigin.UPSTREAM if tier is CacheHitTier.UPSTREAM else CacheOrigin.LOCAL)
    )
    if tier is CacheHitTier.UPSTREAM and resolved is not CacheOrigin.UPSTREAM:
        raise ValueError("tier='upstream' requires origin='upstream'")
    return resolved


def _build_response_cache_info(
    *,
    operation: _CacheOperation,
    cached: bool,
    tier: CacheHitTier,
    now: datetime,
    cached_at: datetime | None,
    ttl_seconds: int | None,
    category: CacheVolatilityTier | None,
    item_count: int,
    estimated_savings_usd: Decimal | None,
    bypass_reason: str | None,
    cache_mode: CacheMode | None,
    origin: CacheOrigin | None = None,
    similarity: float | None = None,
    matched_query: str | None = None,
    model_inference_ms: float | None = None,
    etag: str | None = None,
) -> ResponseCacheInfo:
    resolved_tier, resolved_mode = _validate_tier_and_mode(operation, cached, tier, cache_mode)
    resolved_origin = _resolve_origin(cached, resolved_tier, origin)
    _validate_numeric_provenance(
        ttl_seconds=ttl_seconds,
        estimated_savings_usd=estimated_savings_usd,
        similarity=similarity,
        model_inference_ms=model_inference_ms,
    )
    resolved_category = CacheVolatilityTier(category) if category is not None else None
    resolved_cached_at = _as_utc(cached_at) if cached and cached_at is not None else None
    age_seconds = (
        compute_age_seconds(resolved_cached_at, _as_utc(now))
        if resolved_cached_at is not None
        else None
    )
    cached_items, live_items = (item_count, 0) if cached else (0, item_count)
    return ResponseCacheInfo(
        cached=cached,
        tier=resolved_tier,
        origin=resolved_origin,
        cached_at=resolved_cached_at,
        age_seconds=age_seconds,
        ttl_seconds=ttl_seconds,
        category=resolved_category,
        similarity=similarity if cached else None,
        matched_query=matched_query if cached else None,
        cached_item_count=cached_items,
        live_item_count=live_items,
        estimated_savings_usd=estimated_savings_usd if cached else None,
        bypass_reason=_resolve_bypass_reason(cached, bypass_reason, resolved_mode),
        etag=etag,
        model_inference_ms=model_inference_ms,
    )


def stamp_search_cache_info(
    response: SearchResponse,
    *,
    cached: bool,
    tier: CacheHitTier,
    now: datetime,
    cached_at: datetime | None = None,
    ttl_seconds: int | None = None,
    category: CacheVolatilityTier | None = None,
    origin: CacheOrigin | None = None,
    similarity: float | None = None,
    matched_query: str | None = None,
    estimated_savings_usd: Decimal | None = None,
    bypass_reason: str | None = None,
    model_inference_ms: float | None = None,
    cache_mode: CacheMode | None = None,
) -> SearchResponse:
    """Attach response-level and per-item cache provenance without mutating ``response``."""
    response_info = _build_response_cache_info(
        operation="search",
        cached=cached,
        tier=tier,
        now=now,
        cached_at=cached_at,
        ttl_seconds=ttl_seconds,
        category=category,
        item_count=len(response.results),
        estimated_savings_usd=estimated_savings_usd,
        bypass_reason=bypass_reason,
        cache_mode=cache_mode,
        origin=origin,
        similarity=similarity,
        matched_query=matched_query,
        model_inference_ms=model_inference_ms,
    )
    item_info = ItemCacheInfo(
        cached=cached,
        tier=response_info.tier if cached else None,
        origin=response_info.origin if cached else None,
        cached_at=response_info.cached_at,
        age_seconds=response_info.age_seconds,
        category=response_info.category if cached else None,
        similarity=response_info.similarity,
        matched_query=response_info.matched_query,
    )
    stamped_results = [
        item.model_copy(deep=True, update={"cache": item_info}) for item in response.results
    ]
    return response.model_copy(
        deep=True, update={"results": stamped_results, "cache": response_info}
    )


def stamp_fetch_cache_info(
    response: FetchResponse,
    *,
    cached: bool,
    tier: CacheHitTier,
    now: datetime,
    cached_at: datetime | None = None,
    ttl_seconds: int | None = None,
    category: CacheVolatilityTier | None = None,
    origin: CacheOrigin | None = None,
    estimated_savings_usd: Decimal | None = None,
    bypass_reason: str | None = None,
    etag: str | None = None,
    cache_mode: CacheMode | None = None,
) -> FetchResponse:
    """Attach response-level cache provenance without mutating ``response``."""
    response_info = _build_response_cache_info(
        operation="fetch",
        cached=cached,
        tier=tier,
        now=now,
        cached_at=cached_at,
        ttl_seconds=ttl_seconds,
        category=category,
        item_count=1,
        estimated_savings_usd=estimated_savings_usd,
        bypass_reason=bypass_reason,
        cache_mode=cache_mode,
        origin=origin,
        etag=etag,
    )
    return response.model_copy(deep=True, update={"cache": response_info})


__all__ = [
    "is_cacheable_fetch_response",
    "is_cacheable_search_response",
    "slice_fetch_response",
    "slice_search_response",
    "stamp_fetch_cache_info",
    "stamp_search_cache_info",
]
