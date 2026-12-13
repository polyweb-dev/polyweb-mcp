"""Unit tests for response cacheability gates, deep-copy slicing, and provenance stamping."""

from __future__ import annotations

import inspect
import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, cast

import pytest

from polyweb.models.cache import CacheHitTier, CacheMode, CacheVolatilityTier, ResponseCacheInfo
from polyweb.models.contracts import (
    FetchedDocument,
    FetchResponse,
    ProviderTraceItem,
    SearchResponse,
    SearchResult,
    UsageEvent,
    UsageOperation,
    UsageStatus,
)
from polyweb.services import cache_provenance as cache_provenance_module
from polyweb.services.cache_provenance import (
    is_cacheable_fetch_response,
    is_cacheable_search_response,
    slice_fetch_response,
    slice_search_response,
    stamp_fetch_cache_info,
    stamp_search_cache_info,
)

NOW = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)


def _usage(
    *,
    operation: UsageOperation = UsageOperation.SEARCH,
    status: UsageStatus = UsageStatus.SUCCESS,
) -> UsageEvent:
    return UsageEvent(
        provider="exa",
        operation=operation,
        units=Decimal("1"),
        observed_at=NOW,
        status=status,
        metadata={"trace": {"id": "req-1"}},
    )


def _search_response(
    *,
    query: str = "python asyncio tutorial",
    results: list[SearchResult] | None = None,
    total_results: int | None = 42,
    usage: UsageEvent | None = None,
    waterfall: list[ProviderTraceItem] | None = None,
    cache: ResponseCacheInfo | None = None,
) -> SearchResponse:
    default_results = [
        SearchResult(
            title=f"Result {index}",
            url=f"https://example.com/articles/{index}",
            snippet=f"Clean technical summary number {index}.",
            metadata={"nested": {"rank": index}, "tags": [f"tag-{index}"]},
            sources=["exa"],
        )
        for index in range(5)
    ]
    return SearchResponse(
        query=query,
        provider="exa",
        results=default_results if results is None else results,
        total_results=total_results,
        usage=usage,
        participating_providers=["exa"],
        waterfall=[] if waterfall is None else waterfall,
        provider_metadata={"vendor": {"region": "us-east-1"}, "flags": ["fresh"]},
        cache=cache,
    )


def _fetch_response(
    *,
    url: str = "https://docs.python.org/3/library/asyncio.html",
    title: str | None = "asyncio documentation",
    content: str = "Asyncio provides infrastructure for writing concurrent Python code.",
    usage: UsageEvent | None = None,
    metadata: dict[str, Any] | None = None,
) -> FetchResponse:
    default_metadata: dict[str, Any] = {
        "headers": {"etag": '"v1"', "content-type": "text/html"},
        "tags": ["python", "stdlib"],
    }
    return FetchResponse(
        provider="firecrawl",
        document=FetchedDocument(
            url=url,
            title=title,
            content=content,
            fetched_at=NOW,
            metadata=default_metadata if metadata is None else metadata,
        ),
        usage=usage,
        provider_metadata={"fetch": {"attempt": 1}},
    )


# ------------------------------------------------------- Response Cacheability


def test_is_cacheable_search_response_accepts_clean_payloads_and_public_contact_emails() -> None:
    clean = _search_response(
        usage=_usage(operation=UsageOperation.SEARCH, status=UsageStatus.SUCCESS),
        waterfall=[
            ProviderTraceItem(provider="brave", status="timeout", error="timed out"),
            ProviderTraceItem(provider="exa", status="success", results_count=5),
        ],
    )
    assert is_cacheable_search_response(clean) is True
    assert is_cacheable_search_response(clean, ttl_seconds=300) is True

    title_only = _search_response(
        results=[
            SearchResult(title="Clean title only", url="https://example.com/ok", snippet=""),
        ]
    )
    assert is_cacheable_search_response(title_only) is True

    # SEC-06: public web snippets legitimately contain public contact email addresses.
    public_email = _search_response(
        results=[
            SearchResult(
                title="Contact",
                url="https://example.com/contact",
                snippet="Reach support@example.com for documentation questions.",
            ),
        ]
    )
    assert is_cacheable_search_response(public_email) is True


@pytest.mark.parametrize(
    ("response", "ttl_seconds"),
    [
        (_search_response(results=[]), None),
        (_search_response(), 0),
        (_search_response(), -60),
        (_search_response(usage=_usage(status=UsageStatus.FAILURE)), 300),
        (
            _search_response(
                waterfall=[
                    ProviderTraceItem(provider="exa", status="error", error="500"),
                    ProviderTraceItem(provider="tavily", status="timeout", error="timeout"),
                ]
            ),
            300,
        ),
        (_search_response(query="invoice for alice@example.com"), 300),
        (_search_response(query="lookup ssn 123-45-6789"), 300),
        (_search_response(query="Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9_abcdef"), 300),
        (_search_response(query="internal wiki.corp.internal status"), 300),
        (
            _search_response(
                results=[
                    SearchResult(
                        title="Admin panel",
                        url="http://10.0.0.5/dashboard",
                        snippet="Internal status page",
                    )
                ]
            ),
            300,
        ),
        (
            _search_response(
                results=[
                    SearchResult(
                        title="Credentials in URL",
                        url="https://user:secret@example.com/private",
                        snippet="Private resource",
                    )
                ]
            ),
            300,
        ),
        (
            _search_response(
                results=[
                    SearchResult(
                        title="Query secret in URL",
                        url="https://example.com/docs?api_key=abcdef1234567890",
                        snippet="Docs",
                    )
                ]
            ),
            300,
        ),
        (
            _search_response(
                results=[
                    SearchResult(
                        title="Clean first",
                        url="https://example.com/clean",
                        snippet="All good here",
                    ),
                    SearchResult(
                        title="Leaked key",
                        url="https://example.com/leak",
                        snippet="token sk-proj-abcdefghijklmnopqrstuvwxyz123456",
                    ),
                ]
            ),
            300,
        ),
        (
            _search_response(
                results=[
                    SearchResult(
                        title="AKIAIOSFODNN7EXAMPLE config",
                        url="https://example.com/config",
                        snippet="Configuration guide",
                    )
                ]
            ),
            300,
        ),
        (
            _search_response(
                results=[
                    SearchResult(
                        title="Attention Required! | Cloudflare",
                        url="https://example.com/blocked",
                        snippet="Please enable JavaScript and cookies to continue",
                    )
                ]
            ),
            300,
        ),
        (
            _search_response(
                results=[
                    SearchResult(
                        title="Attention Required! | Cloudflare",
                        url="https://example.com/blocked-title-only",
                        snippet="",
                    )
                ]
            ),
            300,
        ),
        (
            _search_response(
                results=[
                    SearchResult(
                        title="   ",
                        url="https://example.com/blank-item",
                        snippet="   ",
                    )
                ]
            ),
            300,
        ),
    ],
)
def test_is_cacheable_search_response_rejects_empty_failed_sensitive_and_soft_blocked(
    response: SearchResponse,
    ttl_seconds: int | None,
) -> None:
    assert is_cacheable_search_response(response, ttl_seconds=ttl_seconds) is False


def test_is_cacheable_search_response_blank_snippet_does_not_duplicate_title_m1() -> None:
    # Reverse-ordered terms ("Cloudflare" before "just a moment") must not falsely match
    # across a duplicated title boundary when snippet is empty or whitespace-only.
    title = "How Cloudflare handles traffic in just a moment"
    for snippet in ("", "   \n\t  ", "Technical blog post."):
        response = _search_response(
            results=[SearchResult(title=title, url="https://example.com/cf", snippet=snippet)]
        )
        assert is_cacheable_search_response(response) is True

    # Genuine ordered soft-block pairs still reject both title-only and title+snippet items.
    ordered_title_only = _search_response(
        results=[
            SearchResult(
                title="Just a moment... Cloudflare",
                url="https://example.com/cf-block",
                snippet="",
            )
        ]
    )
    assert is_cacheable_search_response(ordered_title_only) is False

    ordered_title_and_snippet = _search_response(
        results=[
            SearchResult(
                title="Just a moment...",
                url="https://example.com/cf-split",
                snippet="Checking your browser before accessing Cloudflare.",
            )
        ]
    )
    assert is_cacheable_search_response(ordered_title_and_snippet) is False


def test_is_cacheable_fetch_response_accepts_clean_pages_and_public_contact_emails() -> None:
    clean = _fetch_response(
        usage=_usage(operation=UsageOperation.FETCH, status=UsageStatus.SUCCESS)
    )
    assert is_cacheable_fetch_response(clean) is True
    assert is_cacheable_fetch_response(clean, ttl_seconds=3600) is True

    untitled = _fetch_response(title=None)
    assert is_cacheable_fetch_response(untitled) is True

    # SEC-06: public web pages commonly include public contact email addresses in footers.
    with_footer_email = _fetch_response(
        content="Python reference documentation. Contact docs@example.org for errata."
    )
    assert is_cacheable_fetch_response(with_footer_email) is True


@pytest.mark.parametrize(
    ("response", "ttl_seconds"),
    [
        (_fetch_response(), 0),
        (_fetch_response(), -5),
        (
            _fetch_response(
                usage=_usage(operation=UsageOperation.FETCH, status=UsageStatus.FAILURE)
            ),
            3600,
        ),
        (_fetch_response(content=""), 3600),
        (_fetch_response(content="   \n\t  "), 3600),
        (
            _fetch_response(
                title="Just a moment...",
                content="Checking your browser before accessing via Cloudflare.",
            ),
            3600,
        ),
        (
            _fetch_response(
                title="Challenge",
                content="<div class='cf-turnstile'></div> Please verify you are human",
            ),
            3600,
        ),
        (_fetch_response(url="http://127.0.0.1:8080/metrics"), 3600),
        (_fetch_response(url="http://169.254.169.254/latest/meta-data"), 3600),
        (_fetch_response(url="https://db.corp.internal/status"), 3600),
        (_fetch_response(url="https://user:pass@example.com/private"), 3600),
        (_fetch_response(url="https://example.com/users/alice%40example.com/profile"), 3600),
        (_fetch_response(title="AKIAIOSFODNN7EXAMPLE config", content="Normal page body"), 3600),
        (
            _fetch_response(
                content=(
                    "Authorization: Bearer "
                    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTYifQ.abcdefghijklmnop"
                )
            ),
            3600,
        ),
        (
            _fetch_response(
                content="Internal mirror at http://10.0.0.12:9000/export for engineering only."
            ),
            3600,
        ),
    ],
)
def test_is_cacheable_fetch_response_rejects_empty_failed_sensitive_and_soft_blocked(
    response: FetchResponse,
    ttl_seconds: int | None,
) -> None:
    assert is_cacheable_fetch_response(response, ttl_seconds=ttl_seconds) is False


# ------------------------------------------------ Deep-Copy Non-Mutating Slice


def test_slice_search_response_deep_copies_without_mutating_original() -> None:
    cached_at = NOW - timedelta(seconds=30)
    original = stamp_search_cache_info(
        _search_response(total_results=42),
        cached=True,
        tier=CacheHitTier.EXACT,
        now=NOW,
        cached_at=cached_at,
        ttl_seconds=300,
        category=CacheVolatilityTier.SEMI_STATIC,
    )
    snapshot = deepcopy(original.model_dump())

    sliced = slice_search_response(original, limit=2)
    assert len(sliced.results) == 2
    assert [item.title for item in sliced.results] == ["Result 0", "Result 1"]
    assert sliced.total_results == 42
    assert sliced.cache is not None
    assert sliced.cache.cached_item_count == 2
    assert sliced.cache.live_item_count == 0

    # Mutate nested structures on the sliced copy and prove original stays untouched.
    sliced.results[0].metadata["nested"]["rank"] = 999
    sliced.results[0].metadata["tags"].append("mutated")
    sliced.results[0].sources.append("mutated-source")
    assert sliced.provider_metadata is not None
    sliced.provider_metadata["vendor"]["region"] = "mutated"
    sliced.provider_metadata["flags"].append("mutated")
    sliced.participating_providers.append("mutated-provider")
    sliced.results.clear()

    assert original.model_dump() == snapshot
    assert len(original.results) == 5
    assert original.results[0].metadata["nested"]["rank"] == 0
    assert original.results[0].metadata["tags"] == ["tag-0"]


def test_slice_search_response_preserves_unsliced_and_unstamped_responses_and_validates_limit() -> (
    None
):
    unstamped = _search_response(
        total_results=5,
        usage=_usage(operation=UsageOperation.SEARCH, status=UsageStatus.SUCCESS),
        waterfall=[ProviderTraceItem(provider="exa", status="success", results_count=5)],
    )
    snapshot = deepcopy(unstamped.model_dump())

    widened = slice_search_response(unstamped, limit=20)
    assert widened is not unstamped
    assert len(widened.results) == 5
    assert widened.cache is None
    widened.results[0].metadata["nested"]["rank"] = 123
    assert widened.usage is not None
    widened.usage.metadata["trace"]["id"] = "mutated"
    widened.waterfall[0].status = "mutated"
    assert unstamped.model_dump() == snapshot

    # Slicing a stamped miss updates live_item_count consistently.
    stamped_miss = stamp_search_cache_info(
        unstamped,
        cached=False,
        tier=CacheHitTier.MISS,
        now=NOW,
    )
    sliced_miss = slice_search_response(stamped_miss, limit=2)
    assert sliced_miss.cache is not None
    assert sliced_miss.cache.cached_item_count == 0
    assert sliced_miss.cache.live_item_count == 2

    for bad_limit in (0, -1, -100):
        with pytest.raises(ValueError, match="limit"):
            slice_search_response(unstamped, limit=bad_limit)


def test_slice_fetch_response_deep_copies_nested_metadata_before_truncation_b2() -> None:
    original = _fetch_response(content="X" * 400)
    snapshot = deepcopy(original.model_dump())

    # Truncating path (B2): deep-copy document.metadata BEFORE adding "truncated": True.
    sliced = slice_fetch_response(original, max_chars=100)
    assert len(sliced.document.content) == 100
    assert sliced.document.content == "X" * 100
    assert sliced.document.metadata["truncated"] is True
    assert "truncated" not in original.document.metadata

    # Mutate nested dicts and lists on sliced response; original MUST remain isolated.
    sliced.document.metadata["headers"]["etag"] = "MUTATED"
    sliced.document.metadata["tags"].append("MUTATED")
    assert sliced.provider_metadata is not None
    sliced.provider_metadata["fetch"]["attempt"] = 99
    assert original.model_dump() == snapshot
    assert original.document.metadata == {
        "headers": {"etag": '"v1"', "content-type": "text/html"},
        "tags": ["python", "stdlib"],
    }


def test_slice_fetch_response_non_truncating_paths_and_invalid_max_chars() -> None:
    original = _fetch_response(content="A" * 100)
    snapshot = deepcopy(original.model_dump())

    for max_chars in (None, 100, 500):
        copied = slice_fetch_response(original, max_chars=max_chars)
        assert copied is not original
        assert copied.document is not original.document
        assert copied.document.content == "A" * 100
        assert "truncated" not in copied.document.metadata
        copied.document.metadata["headers"]["etag"] = "MUTATED"
        copied.document.metadata["tags"].append("MUTATED")
        assert original.model_dump() == snapshot

    for bad_max_chars in (0, -1, -50):
        with pytest.raises(ValueError, match="max_chars"):
            slice_fetch_response(original, max_chars=bad_max_chars)


# -------------------------------------------------- Typed Provenance Stamping


@pytest.mark.parametrize(
    ("raw_tier", "expected_tier"),
    [
        (CacheHitTier.EXACT, CacheHitTier.EXACT),
        (CacheHitTier.SEMANTIC, CacheHitTier.SEMANTIC),
        (CacheHitTier.BM25, CacheHitTier.BM25),
        (CacheHitTier.HYBRID, CacheHitTier.HYBRID),
        ("exact", CacheHitTier.EXACT),
        ("semantic", CacheHitTier.SEMANTIC),
        ("bm25", CacheHitTier.BM25),
        ("hybrid", CacheHitTier.HYBRID),
    ],
)
def test_stamp_search_cache_info_stamps_hits_and_per_item_provenance_without_mutation(
    raw_tier: CacheHitTier | str,
    expected_tier: CacheHitTier,
) -> None:
    raw = _search_response()
    snapshot = deepcopy(raw.model_dump())
    cached_at = NOW - timedelta(seconds=95)

    stamped = stamp_search_cache_info(
        raw,
        cached=True,
        tier=cast(Any, raw_tier),
        now=NOW,
        cached_at=cached_at,
        ttl_seconds=600,
        category=cast(Any, "evergreen"),
        similarity=0.94,
        matched_query="original query",
        estimated_savings_usd=Decimal("0.005"),
        bypass_reason="ignored_on_hit",
        model_inference_ms=4.25,
        cache_mode=cast(Any, "cached"),
    )

    assert stamped.cache is not None
    assert stamped.cache.cached is True
    assert stamped.cache.tier == expected_tier
    assert stamped.cache.cached_at == cached_at
    assert stamped.cache.age_seconds == 95
    assert stamped.cache.ttl_seconds == 600
    assert stamped.cache.category == CacheVolatilityTier.EVERGREEN
    assert stamped.cache.similarity == 0.94
    assert stamped.cache.matched_query == "original query"
    assert stamped.cache.cached_item_count == 5
    assert stamped.cache.live_item_count == 0
    assert stamped.cache.estimated_savings_usd == Decimal("0.005")
    assert stamped.cache.bypass_reason is None
    assert stamped.cache.model_inference_ms == 4.25

    assert len(stamped.results) == 5
    assert all(
        item.cache is not None
        and item.cache.cached is True
        and item.cache.tier == expected_tier
        and item.cache.cached_at == cached_at
        and item.cache.age_seconds == 95
        and item.cache.category == CacheVolatilityTier.EVERGREEN
        and item.cache.similarity == 0.94
        and item.cache.matched_query == "original query"
        for item in stamped.results
    )

    # Mutating nested fields on stamped copy must never mutate the original cached payload.
    stamped.results[0].metadata["nested"]["rank"] = -1
    stamped.results[0].sources.append("mutated")
    assert stamped.provider_metadata is not None
    stamped.provider_metadata["vendor"]["region"] = "mutated"
    assert raw.model_dump() == snapshot


def test_stamp_search_cache_info_miss_bypass_live_and_clock_edge_cases() -> None:
    raw = _search_response()

    # Miss strips hit-only provenance on both response and items.
    miss = stamp_search_cache_info(
        raw,
        cached=False,
        tier=cast(Any, "miss"),
        now=NOW,
        cached_at=NOW - timedelta(seconds=20),
        ttl_seconds=180,
        category=CacheVolatilityTier.DYNAMIC,
        similarity=0.91,
        matched_query="should be stripped",
        estimated_savings_usd=Decimal("0.01"),
        model_inference_ms=3.5,
        cache_mode=cast(Any, "auto"),
    )
    assert miss.cache is not None
    assert miss.cache.cached is False
    assert miss.cache.tier == CacheHitTier.MISS
    assert miss.cache.cached_at is None
    assert miss.cache.age_seconds is None
    assert miss.cache.ttl_seconds == 180
    assert miss.cache.category == CacheVolatilityTier.DYNAMIC
    assert miss.cache.similarity is None
    assert miss.cache.matched_query is None
    assert miss.cache.estimated_savings_usd is None
    assert miss.cache.cached_item_count == 0
    assert miss.cache.live_item_count == 5
    assert miss.cache.bypass_reason is None
    assert miss.cache.model_inference_ms == 3.5
    assert all(
        item.cache is not None
        and item.cache.cached is False
        and item.cache.tier is None
        and item.cache.cached_at is None
        and item.cache.age_seconds is None
        and item.cache.category is None
        and item.cache.similarity is None
        and item.cache.matched_query is None
        for item in miss.results
    )

    # LIVE + BYPASS defaults bypass_reason (including raw string "live"/"bypass" and blank reason).
    live_default = stamp_search_cache_info(
        raw,
        cached=False,
        tier=cast(Any, "bypass"),
        now=NOW,
        bypass_reason="   ",
        cache_mode=cast(Any, "live"),
    )
    assert live_default.cache is not None
    assert live_default.cache.tier == CacheHitTier.BYPASS
    assert live_default.cache.bypass_reason == "cache_mode_live"

    # Explicit bypass_reason wins over default cache_mode_live.
    explicit_bypass = stamp_search_cache_info(
        raw,
        cached=False,
        tier=CacheHitTier.BYPASS,
        now=NOW,
        bypass_reason="compliance:zdr",
        cache_mode=CacheMode.LIVE,
    )
    assert explicit_bypass.cache is not None
    assert explicit_bypass.cache.bypass_reason == "compliance:zdr"

    # Clock skew (cached_at > now) clamps age_seconds to 0; offset timezones normalize to UTC.
    plus_two = timezone(timedelta(hours=2))
    future_cached_at = datetime(2026, 12, 10, 14, 1, 0, tzinfo=plus_two)  # 12:01 UTC (> 12:00)
    skewed_hit = stamp_search_cache_info(
        raw,
        cached=True,
        tier=CacheHitTier.EXACT,
        now=NOW,
        cached_at=future_cached_at,
    )
    assert skewed_hit.cache is not None
    assert skewed_hit.cache.cached_at == datetime(2026, 12, 10, 12, 1, 0, tzinfo=UTC)
    assert skewed_hit.cache.age_seconds == 0

    # Hit without cached_at leaves cached_at and age_seconds as None.
    no_timestamp_hit = stamp_search_cache_info(
        raw,
        cached=True,
        tier=CacheHitTier.EXACT,
        now=NOW,
        cached_at=None,
    )
    assert no_timestamp_hit.cache is not None
    assert no_timestamp_hit.cache.cached_at is None
    assert no_timestamp_hit.cache.age_seconds is None


def test_stamp_fetch_cache_info_hits_misses_bypasses_and_non_mutation() -> None:
    raw = _fetch_response()
    snapshot = deepcopy(raw.model_dump())

    # Naive timestamps normalize to UTC and compute exact age_seconds.
    hit = stamp_fetch_cache_info(
        raw,
        cached=True,
        tier=cast(Any, "url"),
        now=datetime(2026, 12, 10, 12, 0, 45),
        cached_at=datetime(2026, 12, 10, 12, 0, 0),
        ttl_seconds=3600,
        category=CacheVolatilityTier.SEMI_STATIC,
        estimated_savings_usd=Decimal("0.002"),
        etag='"v1"',
        cache_mode=CacheMode.AUTO,
    )
    assert hit.cache is not None
    assert hit.cache.cached is True
    assert hit.cache.tier == CacheHitTier.URL
    assert hit.cache.cached_at == datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    assert hit.cache.age_seconds == 45
    assert hit.cache.ttl_seconds == 3600
    assert hit.cache.category == CacheVolatilityTier.SEMI_STATIC
    assert hit.cache.cached_item_count == 1
    assert hit.cache.live_item_count == 0
    assert hit.cache.estimated_savings_usd == Decimal("0.002")
    assert hit.cache.etag == '"v1"'
    assert hit.cache.bypass_reason is None

    # Mutating nested metadata on stamped copy must never mutate the cached original.
    hit.document.metadata["headers"]["etag"] = "MUTATED"
    hit.document.metadata["tags"].append("MUTATED")
    assert raw.model_dump() == snapshot

    # Fetch miss preserves etag and clears hit-only fields.
    miss = stamp_fetch_cache_info(
        raw,
        cached=False,
        tier=CacheHitTier.MISS,
        now=NOW,
        cached_at=NOW - timedelta(seconds=10),
        ttl_seconds=3600,
        category=CacheVolatilityTier.SEMI_STATIC,
        estimated_savings_usd=Decimal("0.002"),
        etag='"v2"',
    )
    assert miss.cache is not None
    assert miss.cache.cached is False
    assert miss.cache.tier == CacheHitTier.MISS
    assert miss.cache.cached_at is None
    assert miss.cache.age_seconds is None
    assert miss.cache.estimated_savings_usd is None
    assert miss.cache.cached_item_count == 0
    assert miss.cache.live_item_count == 1
    assert miss.cache.etag == '"v2"'

    # Fetch LIVE bypass defaults bypass_reason cleanly.
    live_bypass = stamp_fetch_cache_info(
        raw,
        cached=False,
        tier=CacheHitTier.BYPASS,
        now=NOW,
        cache_mode=cast(Any, "live"),
    )
    assert live_bypass.cache is not None
    assert live_bypass.cache.cached is False
    assert live_bypass.cache.tier == CacheHitTier.BYPASS
    assert live_bypass.cache.bypass_reason == "cache_mode_live"


@pytest.mark.parametrize(
    ("cached", "tier", "cache_mode", "category", "savings"),
    [
        # LIVE mode cannot stamp cached hits (enum or raw string).
        (True, CacheHitTier.EXACT, CacheMode.LIVE, None, None),
        (True, "exact", "live", None, None),
        # LIVE mode requires BYPASS tier (rejects MISS for enum and raw string).
        (False, CacheHitTier.MISS, CacheMode.LIVE, None, None),
        (False, "miss", "live", None, None),
        # cached=True rejects MISS, BYPASS, and fetch-only URL tier.
        (True, CacheHitTier.MISS, None, None, None),
        (True, CacheHitTier.BYPASS, None, None, None),
        (True, "miss", None, None, None),
        (True, "bypass", None, None, None),
        (True, CacheHitTier.URL, None, None, None),
        # cached=False rejects all hit tiers.
        (False, CacheHitTier.EXACT, None, None, None),
        (False, CacheHitTier.SEMANTIC, None, None, None),
        (False, CacheHitTier.BM25, None, None, None),
        (False, CacheHitTier.HYBRID, None, None, None),
        (False, CacheHitTier.URL, None, None, None),
        (False, "semantic", None, None, None),
        # Unknown StrEnum values fail closed.
        (False, "bogus", None, None, None),
        (False, CacheHitTier.BYPASS, "bogus", None, None),
        (False, CacheHitTier.MISS, None, "bogus", None),
        # Negative or non-finite savings rejected on both hits and misses.
        (True, CacheHitTier.EXACT, None, None, Decimal("-0.001")),
        (False, CacheHitTier.MISS, None, None, Decimal("-0.001")),
        (True, CacheHitTier.EXACT, None, None, Decimal("NaN")),
        (True, CacheHitTier.EXACT, None, None, Decimal("Infinity")),
    ],
)
def test_stamp_search_cache_info_rejects_invalid_combinations_m1(
    cached: bool,
    tier: Any,
    cache_mode: Any,
    category: Any,
    savings: Decimal | None,
) -> None:
    raw = _search_response()
    with pytest.raises(ValueError):
        stamp_search_cache_info(
            raw,
            cached=cached,
            tier=tier,
            now=NOW,
            cache_mode=cache_mode,
            category=category,
            estimated_savings_usd=savings,
        )


@pytest.mark.parametrize(
    ("cached", "tier", "cache_mode", "savings"),
    [
        (True, CacheHitTier.URL, CacheMode.LIVE, None),
        (True, "url", "live", None),
        (False, CacheHitTier.MISS, CacheMode.LIVE, None),
        (False, "miss", "live", None),
        (True, CacheHitTier.MISS, None, None),
        (True, CacheHitTier.BYPASS, None, None),
        (True, CacheHitTier.EXACT, None, None),
        (True, CacheHitTier.SEMANTIC, None, None),
        (False, CacheHitTier.URL, None, None),
        (False, "url", None, None),
        (True, CacheHitTier.URL, None, Decimal("-0.01")),
        (False, CacheHitTier.MISS, None, Decimal("-0.01")),
    ],
)
def test_stamp_fetch_cache_info_rejects_invalid_combinations_m1(
    cached: bool,
    tier: Any,
    cache_mode: Any,
    savings: Decimal | None,
) -> None:
    raw = _fetch_response()
    with pytest.raises(ValueError):
        stamp_fetch_cache_info(
            raw,
            cached=cached,
            tier=tier,
            now=NOW,
            cache_mode=cache_mode,
            estimated_savings_usd=savings,
        )


def test_stamp_functions_enforce_per_operation_keyword_signatures_and_public_surface() -> None:
    raw_search = _search_response()
    raw_fetch = _fetch_response()

    # Search stamping must reject fetch-only etag; fetch stamping must reject search-only fields.
    with pytest.raises(TypeError):
        cast(Any, stamp_search_cache_info)(
            raw_search, cached=True, tier=CacheHitTier.EXACT, now=NOW, etag='"v1"'
        )
    for forbidden_kwarg in (
        {"similarity": 0.9},
        {"matched_query": "q"},
        {"model_inference_ms": 1.2},
    ):
        with pytest.raises(TypeError):
            cast(Any, stamp_fetch_cache_info)(
                raw_fetch, cached=True, tier=CacheHitTier.URL, now=NOW, **forbidden_kwarg
            )

    search_params = set(inspect.signature(stamp_search_cache_info).parameters)
    fetch_params = set(inspect.signature(stamp_fetch_cache_info).parameters)
    assert "etag" not in search_params
    assert {"similarity", "matched_query", "model_inference_ms"}.isdisjoint(fetch_params)

    # Bounded ResponseCacheInfo fields fail closed on negative or out-of-range inputs.
    with pytest.raises(ValueError):
        stamp_search_cache_info(
            raw_search, cached=True, tier=CacheHitTier.EXACT, now=NOW, ttl_seconds=-1
        )
    with pytest.raises(ValueError):
        stamp_search_cache_info(
            raw_search, cached=True, tier=CacheHitTier.SEMANTIC, now=NOW, similarity=1.5
        )
    with pytest.raises(ValueError):
        stamp_search_cache_info(
            raw_search, cached=True, tier=CacheHitTier.EXACT, now=NOW, model_inference_ms=-0.5
        )

    assert cache_provenance_module.__all__ == [
        "is_cacheable_fetch_response",
        "is_cacheable_search_response",
        "slice_fetch_response",
        "slice_search_response",
        "stamp_fetch_cache_info",
        "stamp_search_cache_info",
    ]


# ----------------------------------------- Numeric & Finite Boundary Guards


@pytest.mark.parametrize("bad_int", [True, False, 1.5, "2"])
def test_numeric_boundaries_reject_booleans_and_non_integer_types_m1(bad_int: Any) -> None:
    search_resp = _search_response()
    empty_search = _search_response(results=[])
    fetch_resp = _fetch_response(content="X" * 50)

    with pytest.raises(TypeError, match="limit"):
        slice_search_response(search_resp, limit=bad_int)
    with pytest.raises(TypeError, match="max_chars"):
        slice_fetch_response(fetch_resp, max_chars=bad_int)
    with pytest.raises(TypeError, match="ttl_seconds"):
        is_cacheable_search_response(search_resp, ttl_seconds=bad_int)
    with pytest.raises(TypeError, match="ttl_seconds"):
        is_cacheable_search_response(empty_search, ttl_seconds=bad_int)
    with pytest.raises(TypeError, match="ttl_seconds"):
        is_cacheable_fetch_response(fetch_resp, ttl_seconds=bad_int)

    for cached, tier in ((True, CacheHitTier.EXACT), (False, CacheHitTier.MISS)):
        with pytest.raises(TypeError, match="ttl_seconds"):
            stamp_search_cache_info(
                search_resp, cached=cached, tier=tier, now=NOW, ttl_seconds=bad_int
            )
    for cached, tier in ((True, CacheHitTier.URL), (False, CacheHitTier.MISS)):
        with pytest.raises(TypeError, match="ttl_seconds"):
            stamp_fetch_cache_info(
                fetch_resp, cached=cached, tier=tier, now=NOW, ttl_seconds=bad_int
            )


def test_numeric_boundaries_accept_exact_lower_bounds_and_reject_invalid_int_edges_m1() -> None:
    search_resp = _search_response()
    fetch_resp = _fetch_response(content="ABCD")

    with pytest.raises(TypeError, match="limit"):
        slice_search_response(search_resp, limit=cast(Any, None))
    assert len(slice_search_response(search_resp, limit=1).results) == 1

    truncated_one = slice_fetch_response(fetch_resp, max_chars=1)
    assert truncated_one.document.content == "A"
    assert truncated_one.document.metadata["truncated"] is True

    zero_ttl_search = stamp_search_cache_info(
        search_resp, cached=False, tier=CacheHitTier.MISS, now=NOW, ttl_seconds=0
    )
    assert zero_ttl_search.cache is not None
    assert zero_ttl_search.cache.ttl_seconds == 0

    zero_ttl_fetch = stamp_fetch_cache_info(
        fetch_resp, cached=False, tier=CacheHitTier.MISS, now=NOW, ttl_seconds=0
    )
    assert zero_ttl_fetch.cache is not None
    assert zero_ttl_fetch.cache.ttl_seconds == 0

    with pytest.raises(ValueError, match="ttl_seconds"):
        stamp_fetch_cache_info(
            fetch_resp, cached=True, tier=CacheHitTier.URL, now=NOW, ttl_seconds=-1
        )


@pytest.mark.parametrize("bad_savings", [True, False, 0.01, 1, "0.01"])
def test_validate_savings_rejects_booleans_and_non_decimal_types_without_attribute_error_m1(
    bad_savings: Any,
) -> None:
    search_resp = _search_response()
    fetch_resp = _fetch_response()

    for cached, tier in ((True, CacheHitTier.EXACT), (False, CacheHitTier.MISS)):
        with pytest.raises(TypeError, match="estimated_savings_usd"):
            stamp_search_cache_info(
                search_resp,
                cached=cached,
                tier=tier,
                now=NOW,
                estimated_savings_usd=bad_savings,
            )
    for cached, tier in ((True, CacheHitTier.URL), (False, CacheHitTier.MISS)):
        with pytest.raises(TypeError, match="estimated_savings_usd"):
            stamp_fetch_cache_info(
                fetch_resp,
                cached=cached,
                tier=tier,
                now=NOW,
                estimated_savings_usd=bad_savings,
            )


def test_validate_savings_accepts_zero_and_rejects_snan_and_negative_infinity_m1() -> None:
    search_resp = _search_response()
    zero_hit = stamp_search_cache_info(
        search_resp,
        cached=True,
        tier=CacheHitTier.EXACT,
        now=NOW,
        estimated_savings_usd=Decimal("0"),
    )
    assert zero_hit.cache is not None
    assert zero_hit.cache.estimated_savings_usd == Decimal("0")

    for bad_decimal in (Decimal("sNaN"), Decimal("-Infinity")):
        with pytest.raises(ValueError, match="estimated_savings_usd"):
            stamp_search_cache_info(
                search_resp,
                cached=True,
                tier=CacheHitTier.EXACT,
                now=NOW,
                estimated_savings_usd=bad_decimal,
            )


@pytest.mark.parametrize(
    ("cached", "tier"),
    [(True, CacheHitTier.SEMANTIC), (False, CacheHitTier.MISS)],
)
def test_stamp_search_cache_info_validates_finite_model_inference_ms_and_symmetric_similarity_m2(
    cached: bool,
    tier: CacheHitTier,
) -> None:
    raw = _search_response()

    for bad_ms in (float("inf"), float("-inf"), float("nan"), -1.0, -0.001):
        with pytest.raises(ValueError, match="model_inference_ms"):
            stamp_search_cache_info(
                raw, cached=cached, tier=tier, now=NOW, model_inference_ms=bad_ms
            )
    for bad_ms_type in (True, False, "1.5"):
        with pytest.raises(TypeError, match="model_inference_ms"):
            stamp_search_cache_info(
                raw, cached=cached, tier=tier, now=NOW, model_inference_ms=cast(Any, bad_ms_type)
            )

    for bad_sim in (float("nan"), float("inf"), float("-inf"), -0.1, 1.01, 99.0):
        with pytest.raises(ValueError, match="similarity"):
            stamp_search_cache_info(raw, cached=cached, tier=tier, now=NOW, similarity=bad_sim)
    for bad_sim_type in (True, False, "0.9"):
        with pytest.raises(TypeError, match="similarity"):
            stamp_search_cache_info(
                raw, cached=cached, tier=tier, now=NOW, similarity=cast(Any, bad_sim_type)
            )


def test_stamp_search_cache_info_accepts_finite_float_boundaries_and_omits_none_json_m2() -> None:
    raw = _search_response()

    boundary_zero = stamp_search_cache_info(
        raw,
        cached=True,
        tier=CacheHitTier.SEMANTIC,
        now=NOW,
        similarity=0.0,
        model_inference_ms=0.0,
    )
    assert boundary_zero.cache is not None
    assert boundary_zero.cache.similarity == 0.0
    assert boundary_zero.cache.model_inference_ms == 0.0
    dumped_zero = json.loads(boundary_zero.cache.model_dump_json())
    assert dumped_zero["similarity"] == 0.0
    assert dumped_zero["model_inference_ms"] == 0.0

    boundary_one = stamp_search_cache_info(
        raw,
        cached=True,
        tier=CacheHitTier.SEMANTIC,
        now=NOW,
        similarity=1,
        model_inference_ms=0,
    )
    assert boundary_one.cache is not None
    assert boundary_one.cache.similarity == 1.0
    assert boundary_one.cache.model_inference_ms == 0.0

    omitted_ms = stamp_search_cache_info(
        raw,
        cached=True,
        tier=CacheHitTier.EXACT,
        now=NOW,
        model_inference_ms=None,
    )
    assert omitted_ms.cache is not None
    assert "model_inference_ms" not in json.loads(omitted_ms.cache.model_dump_json())

    miss_valid_sim = stamp_search_cache_info(
        raw,
        cached=False,
        tier=CacheHitTier.MISS,
        now=NOW,
        similarity=1.0,
        model_inference_ms=0.0,
    )
    assert miss_valid_sim.cache is not None
    assert miss_valid_sim.cache.similarity is None
    assert miss_valid_sim.cache.model_inference_ms == 0.0


def test_sec06_serper_structured_search_bypasses_html_soft_block_while_fetch_enforces_it() -> None:
    serper_search = SearchResponse(
        query="cloudflare turnstile docs",
        provider="serper",
        results=[
            SearchResult(
                title="Attention Required! | Cloudflare troubleshooting",
                url="https://developers.cloudflare.com/turnstile/",
                snippet="Explains cf-turnstile and verify you are human widgets.",
            )
        ],
    )
    assert is_cacheable_search_response(serper_search, ttl_seconds=300) is True

    # Secrets in Serper search snippets are still rejected.
    serper_secret = serper_search.model_copy(
        update={
            "results": [
                SearchResult(
                    title="Leak",
                    url="https://example.com/leak",
                    snippet="token sk-proj-abcdefghijklmnopqrstuvwxyz123456",
                )
            ]
        }
    )
    assert is_cacheable_search_response(serper_secret, ttl_seconds=300) is False

    # Serper scrape (FetchResponse) still enforces HTML soft-block detection.
    serper_fetch_blocked = _fetch_response(
        title="Just a moment...",
        content="Checking your browser before accessing via Cloudflare.",
    ).model_copy(update={"provider": "serper"})
    assert is_cacheable_fetch_response(serper_fetch_blocked, ttl_seconds=3600) is False
