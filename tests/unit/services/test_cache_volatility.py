"""Unit tests for cache volatility heuristics, TTL clamping, guards, slicing, and provenance."""

from __future__ import annotations

import time
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

import pytest

from polyweb.models.cache import (
    CacheHitTier,
    CacheMode,
    CacheVolatilityTier,
    ClassificationResult,
    ClassifierBackendKind,
    EffectiveCachePolicy,
)
from polyweb.models.contracts import (
    FetchedDocument,
    FetchResponse,
    ProviderTraceItem,
    SearchRequest,
    SearchResponse,
    SearchResult,
    UsageEvent,
    UsageOperation,
    UsageStatus,
)
from polyweb.models.provider_options import (
    BraveSearchOptions,
    ExaSearchOptions,
    FirecrawlSearchOptions,
    FirecrawlSource,
    KeenableSearchOptions,
    SearchProviderOptions,
    TinyfishSearchOptions,
    YouSearchOptions,
)
from polyweb.models.tavily import TavilySearchParams
from polyweb.services.cache_volatility import (
    classify_fetch_url_volatility,
    classify_query_heuristic,
    has_tight_recency_filter,
    is_cacheable_fetch_response,
    is_cacheable_search_response,
    is_entry_fresh,
    passes_lexical_entity_guard,
    refine_volatility_from_results,
    resolve_fetch_ttl,
    resolve_search_ttl,
    slice_fetch_response,
    slice_search_response,
    stamp_fetch_cache_info,
    stamp_search_cache_info,
    ttl_for_volatility,
)


def _search_response(
    *,
    query: str = "qdrant hnsw guide",
    results: list[SearchResult] | None = None,
    usage_status: UsageStatus | None = None,
    waterfall: list[ProviderTraceItem] | None = None,
    total_results: int | None = None,
) -> SearchResponse:
    now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    usage = (
        UsageEvent(
            provider="exa",
            operation=UsageOperation.SEARCH,
            units=Decimal("1"),
            observed_at=now,
            status=usage_status,
        )
        if usage_status is not None
        else None
    )
    items = (
        [
            SearchResult(
                title=f"Result {i}",
                url=f"https://example.com/item/{i}",
                snippet=f"Clean documentation snippet {i}",
                metadata={"rank": i},
                sources=["exa"],
            )
            for i in range(5)
        ]
        if results is None
        else results
    )
    return SearchResponse(
        query=query,
        provider="exa",
        results=items,
        total_results=total_results,
        usage=usage,
        waterfall=waterfall or [],
        provider_metadata={"vendor_id": "abc"},
    )


def _fetch_response(
    *,
    url: str = "https://example.com/docs/guide",
    content: str = "A" * 500,
    title: str | None = "Guide",
    usage_status: UsageStatus | None = None,
    metadata: dict[str, Any] | None = None,
) -> FetchResponse:
    now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    usage = (
        UsageEvent(
            provider="firecrawl",
            operation=UsageOperation.FETCH,
            units=Decimal("1"),
            observed_at=now,
            status=usage_status,
        )
        if usage_status is not None
        else None
    )
    return FetchResponse(
        provider="firecrawl",
        document=FetchedDocument(
            url=url,
            content=content,
            title=title,
            fetched_at=now,
            metadata={"etag": '"v1"'} if metadata is None else metadata,
        ),
        usage=usage,
        provider_metadata={"region": "us"},
    )


# ----------------------------------------------------------------- TTL & UI-09


def test_ttl_for_volatility_enforces_ui09_realtime_zero_and_monotonic_ordering() -> None:
    policy = EffectiveCachePolicy(
        cache_enabled=True,
        cache_ttl_seconds=600,
        cache_ttl_dynamic_seconds=180,
        cache_ttl_evergreen_seconds=604800,
    )
    assert ttl_for_volatility(CacheVolatilityTier.REALTIME, policy) == 0
    assert ttl_for_volatility(CacheVolatilityTier.DYNAMIC, policy) == 180
    assert ttl_for_volatility(CacheVolatilityTier.SEMI_STATIC, policy) == 600
    assert ttl_for_volatility(CacheVolatilityTier.EVERGREEN, policy) == 604800

    # Monotonic invariant even with inverted dynamic / evergreen settings
    inverted = EffectiveCachePolicy(
        cache_enabled=True,
        cache_ttl_seconds=300,
        cache_ttl_dynamic_seconds=1800,
        cache_ttl_evergreen_seconds=60,
    )
    assert ttl_for_volatility(CacheVolatilityTier.REALTIME, inverted) == 0
    assert ttl_for_volatility(CacheVolatilityTier.DYNAMIC, inverted) == 300
    assert ttl_for_volatility(CacheVolatilityTier.SEMI_STATIC, inverted) == 300
    assert ttl_for_volatility(CacheVolatilityTier.EVERGREEN, inverted) == 300

    # Disabled policy or base TTL 0 yields 0 for every tier
    disabled = policy.model_copy(update={"cache_enabled": False})
    zero_base = policy.model_copy(update={"cache_ttl_seconds": 0})
    for tier in CacheVolatilityTier:
        assert ttl_for_volatility(tier, disabled) == 0
        assert ttl_for_volatility(tier, zero_base) == 0
        assert ttl_for_volatility(tier, policy, base_ttl_seconds=0) == 0
        assert ttl_for_volatility(tier, policy, base_ttl_seconds=-10) == 0

    # Accepts valid StrEnum values and fails closed on unknown categories
    assert ttl_for_volatility(cast(Any, "realtime"), policy) == 0
    with pytest.raises(ValueError):
        ttl_for_volatility(cast(Any, "unknown_tier"), policy)


def test_resolve_search_and_fetch_ttl_tightens_time_range_and_caller_max_age() -> None:
    policy = EffectiveCachePolicy(
        cache_enabled=True,
        cache_ttl_seconds=600,
        fetch_cache_ttl_seconds=3600,
        cache_ttl_dynamic_seconds=180,
        cache_ttl_evergreen_seconds=604800,
    )

    # REALTIME is unconditionally 0 across both search and fetch
    assert resolve_search_ttl(CacheVolatilityTier.REALTIME, policy=policy) == 0
    assert (
        resolve_search_ttl(CacheVolatilityTier.REALTIME, policy=policy, caller_max_age_seconds=999)
        == 0
    )
    assert resolve_fetch_ttl(CacheVolatilityTier.REALTIME, policy=policy) == 0

    # Explicit time_range caps tighten search TTL
    for tight in ("hour", "h", "ph", "day", "d", "pd", " DAY "):
        assert (
            resolve_search_ttl(CacheVolatilityTier.EVERGREEN, policy=policy, time_range=tight) == 0
        )
    for weekly in ("week", "w", "pw"):
        assert (
            resolve_search_ttl(CacheVolatilityTier.EVERGREEN, policy=policy, time_range=weekly)
            == 180
        )
        assert (
            resolve_search_ttl(CacheVolatilityTier.SEMI_STATIC, policy=policy, time_range=weekly)
            == 180
        )
    for monthly in ("month", "m", "pm", "year", "y", "py"):
        assert (
            resolve_search_ttl(CacheVolatilityTier.EVERGREEN, policy=policy, time_range=monthly)
            == 600
        )
        # Does not raise DYNAMIC above its own cap
        assert (
            resolve_search_ttl(CacheVolatilityTier.DYNAMIC, policy=policy, time_range=monthly)
            == 180
        )
    # Unrecognized custom range leaves TTL untouched
    assert (
        resolve_search_ttl(
            CacheVolatilityTier.EVERGREEN, policy=policy, time_range="2026-01-01to2026-12-01"
        )
        == 604800
    )

    # Request-level recency options tighten TTL as well
    req_day = SearchRequest(
        query="what is quicksort",
        provider_options=SearchProviderOptions(tavily=TavilySearchParams(time_range="day")),
    )
    req_week = SearchRequest(
        query="what is quicksort",
        provider_options=SearchProviderOptions(tavily=TavilySearchParams(time_range="week")),
    )
    req_days5 = SearchRequest(
        query="what is quicksort",
        provider_options=SearchProviderOptions(tavily=TavilySearchParams(days=5)),
    )
    req_days20 = SearchRequest(
        query="what is quicksort",
        provider_options=SearchProviderOptions(tavily=TavilySearchParams(days=20)),
    )
    req_tf_week = SearchRequest(
        query="what is quicksort",
        provider_options=SearchProviderOptions(
            tinyfish=TinyfishSearchOptions(recency_minutes=4320)
        ),
    )
    req_tf_month = SearchRequest(
        query="what is quicksort",
        provider_options=SearchProviderOptions(
            tinyfish=TinyfishSearchOptions(recency_minutes=20_000)
        ),
    )
    req_brave_pw = SearchRequest(
        query="what is quicksort",
        provider_options=SearchProviderOptions(brave=BraveSearchOptions(freshness="pw")),
    )
    req_you_month = SearchRequest(
        query="what is quicksort",
        provider_options=SearchProviderOptions(you=YouSearchOptions(freshness="month")),
    )
    req_fc_week = SearchRequest(
        query="what is quicksort",
        provider_options=SearchProviderOptions(firecrawl=FirecrawlSearchOptions(tbs="qdr:w")),
    )
    req_fc_month = SearchRequest(
        query="what is quicksort",
        provider_options=SearchProviderOptions(firecrawl=FirecrawlSearchOptions(tbs="qdr:m")),
    )
    req_plain = SearchRequest(query="what is quicksort")
    assert resolve_search_ttl(CacheVolatilityTier.EVERGREEN, policy=policy, request=req_day) == 0
    assert resolve_search_ttl(CacheVolatilityTier.EVERGREEN, policy=policy, request=req_week) == 180
    assert (
        resolve_search_ttl(CacheVolatilityTier.EVERGREEN, policy=policy, request=req_days5) == 180
    )
    assert (
        resolve_search_ttl(CacheVolatilityTier.EVERGREEN, policy=policy, request=req_days20) == 600
    )
    assert (
        resolve_search_ttl(CacheVolatilityTier.EVERGREEN, policy=policy, request=req_tf_week) == 180
    )
    assert (
        resolve_search_ttl(CacheVolatilityTier.EVERGREEN, policy=policy, request=req_tf_month)
        == 600
    )
    assert (
        resolve_search_ttl(CacheVolatilityTier.EVERGREEN, policy=policy, request=req_brave_pw)
        == 180
    )
    assert (
        resolve_search_ttl(CacheVolatilityTier.EVERGREEN, policy=policy, request=req_you_month)
        == 600
    )
    assert (
        resolve_search_ttl(CacheVolatilityTier.EVERGREEN, policy=policy, request=req_fc_week) == 180
    )
    assert (
        resolve_search_ttl(CacheVolatilityTier.EVERGREEN, policy=policy, request=req_fc_month)
        == 600
    )
    assert (
        resolve_search_ttl(CacheVolatilityTier.EVERGREEN, policy=policy, request=req_plain)
        == 604800
    )

    # Caller max_age clamping & safe non-negative integers
    assert (
        resolve_search_ttl(
            CacheVolatilityTier.SEMI_STATIC, policy=policy, caller_max_age_seconds=90
        )
        == 90
    )
    assert (
        resolve_search_ttl(
            CacheVolatilityTier.SEMI_STATIC, policy=policy, caller_max_age_seconds=-5
        )
        == 0
    )
    assert resolve_fetch_ttl(CacheVolatilityTier.DYNAMIC, policy=policy) == 180
    assert resolve_fetch_ttl(CacheVolatilityTier.SEMI_STATIC, policy=policy) == 3600
    assert resolve_fetch_ttl(CacheVolatilityTier.EVERGREEN, policy=policy) == 604800
    assert (
        resolve_fetch_ttl(CacheVolatilityTier.SEMI_STATIC, policy=policy, caller_max_age_seconds=45)
        == 45
    )
    assert (
        resolve_fetch_ttl(CacheVolatilityTier.SEMI_STATIC, policy=policy, caller_max_age_seconds=-1)
        == 0
    )
    assert (
        resolve_fetch_ttl(
            CacheVolatilityTier.SEMI_STATIC,
            policy=policy.model_copy(update={"fetch_cache_ttl_seconds": 0}),
        )
        == 0
    )


def test_is_entry_fresh_checks_expiry_clock_and_caller_max_age() -> None:
    created = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    expires = created + timedelta(seconds=300)

    # Standard freshness & boundary expiry (expires_at is exclusive)
    assert is_entry_fresh(
        created_at=created, expires_at=expires, now=created + timedelta(seconds=299)
    )
    assert not is_entry_fresh(created_at=created, expires_at=expires, now=expires)
    assert not is_entry_fresh(
        created_at=created, expires_at=expires, now=expires + timedelta(seconds=1)
    )

    # Zero/negative TTL entries are never fresh even under slight clock skew
    assert not is_entry_fresh(
        created_at=created, expires_at=created, now=created - timedelta(seconds=1)
    )

    # caller_max_age_seconds enforcement (exact sub-second precision, <= 0 always stale)
    assert is_entry_fresh(
        created_at=created,
        expires_at=expires,
        now=created + timedelta(seconds=60),
        caller_max_age_seconds=60,
    )
    assert not is_entry_fresh(
        created_at=created,
        expires_at=expires,
        now=created + timedelta(seconds=60, microseconds=1),
        caller_max_age_seconds=60,
    )
    assert not is_entry_fresh(
        created_at=created, expires_at=expires, now=created, caller_max_age_seconds=0
    )
    assert not is_entry_fresh(
        created_at=created, expires_at=expires, now=created, caller_max_age_seconds=-10
    )

    # Handles naive timestamps safely as UTC
    naive_created = datetime(2026, 12, 10, 12, 0, 0)
    naive_expires = datetime(2026, 12, 10, 12, 5, 0)
    assert is_entry_fresh(
        created_at=naive_created,
        expires_at=naive_expires,
        now=datetime(2026, 12, 10, 12, 1, 0),
        caller_max_age_seconds=120,
    )


# -------------------------------------------- Heuristic & Result Refinement


@pytest.mark.parametrize(
    ("query", "expected_tier"),
    [
        ("AAPL stock price today", CacheVolatilityTier.REALTIME),
        ("what is the weather in Tokyo", CacheVolatilityTier.REALTIME),
        ("EUR USD exchange rate right now", CacheVolatilityTier.REALTIME),
        ("breaking news earthquake", CacheVolatilityTier.REALTIME),
        ("bitcoin price", CacheVolatilityTier.REALTIME),
        ("qdrant release notes", CacheVolatilityTier.DYNAMIC),
        ("latest pricing comparison", CacheVolatilityTier.DYNAMIC),
        ("best vector database 2026", CacheVolatilityTier.DYNAMIC),
        ("what is reciprocal rank fusion algorithm", CacheVolatilityTier.EVERGREEN),
        ("RFC 9110 http specification", CacheVolatilityTier.EVERGREEN),
        ("big-o notation data structure", CacheVolatilityTier.EVERGREEN),
        ("python asyncio connection pool guide", CacheVolatilityTier.SEMI_STATIC),
    ],
)
def test_classify_query_heuristic_covers_all_four_volatility_tiers(
    query: str, expected_tier: CacheVolatilityTier
) -> None:
    policy = EffectiveCachePolicy(
        cache_enabled=True,
        cache_ttl_seconds=600,
        cache_ttl_dynamic_seconds=180,
        cache_ttl_evergreen_seconds=604800,
    )
    res = classify_query_heuristic(query, policy=policy)
    assert res.category is expected_tier
    assert res.source is ClassifierBackendKind.HEURISTIC
    if expected_tier is CacheVolatilityTier.REALTIME:
        assert res.recommended_ttl_seconds == 0
        assert res.cacheable is False
    else:
        assert res.recommended_ttl_seconds == ttl_for_volatility(expected_tier, policy)
        assert res.cacheable is True


def test_classify_query_heuristic_tight_recency_and_result_signals() -> None:
    policy = EffectiveCachePolicy(cache_ttl_seconds=600, cache_ttl_dynamic_seconds=180)
    now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)

    # Tight recency overrides evergreen query to REALTIME (TTL 0, uncacheable)
    rt = classify_query_heuristic(
        "what is quicksort algorithm", policy=policy, tight_recency=True, now=now
    )
    assert rt.category is CacheVolatilityTier.REALTIME
    assert rt.recommended_ttl_seconds == 0
    assert rt.cacheable is False

    # Naive + aware timestamps from last 3 days (outside 2h breaking window) -> DYNAMIC
    naive_recent = (datetime(2026, 12, 9, 10, 0), datetime(2026, 12, 10, 8, 0))
    dyn = classify_query_heuristic(
        "reciprocal rank fusion", policy=policy, published_dates=naive_recent, now=now
    )
    assert dyn.category is CacheVolatilityTier.DYNAMIC
    assert dyn.recommended_ttl_seconds == 180
    assert dyn.cacheable is True

    # Two breaking timestamps within 2 hours -> REALTIME (TTL 0, uncacheable)
    breaking = (now - timedelta(minutes=20), now - timedelta(minutes=75))
    brk = classify_query_heuristic(
        "what is central bank policy", policy=policy, published_dates=breaking, now=now
    )
    assert brk.category is CacheVolatilityTier.REALTIME
    assert brk.recommended_ttl_seconds == 0
    assert brk.cacheable is False

    # One breaking timestamp + 2 news domains (including subdomain) -> REALTIME
    brk_news = classify_query_heuristic(
        "federal reserve statement",
        policy=policy,
        published_dates=(now - timedelta(minutes=30),),
        result_domains=("www.reuters.com", "edition.cnn.com"),
        now=now,
    )
    assert brk_news.category is CacheVolatilityTier.REALTIME
    assert brk_news.recommended_ttl_seconds == 0
    assert brk_news.cacheable is False

    # Two news domains alone (with old/no timestamps) -> DYNAMIC (and non-news suffix doesn't match)
    news_only = classify_query_heuristic(
        "semiconductor supply chain",
        policy=policy,
        result_domains=("uk.reuters.com", "apnews.com"),
        now=now,
    )
    assert news_only.category is CacheVolatilityTier.DYNAMIC

    non_news = classify_query_heuristic(
        "what is quicksort algorithm",
        policy=policy,
        published_dates=(datetime(2024, 1, 1, 0, 0), datetime(2024, 6, 1, 0, 0)),
        result_domains=("notcnn.com", "myreuters.com", ""),
        now=now,
    )
    assert non_news.category is CacheVolatilityTier.EVERGREEN


def test_has_tight_recency_filter_and_classify_search_request_across_providers() -> None:
    policy = EffectiveCachePolicy(
        cache_enabled=True,
        cache_ttl_seconds=600,
        cache_ttl_dynamic_seconds=180,
        cache_ttl_evergreen_seconds=604800,
    )
    tight_requests = [
        SearchRequest(
            query="what is rust",
            provider_options=SearchProviderOptions(brave=BraveSearchOptions(freshness="pd")),
        ),
        SearchRequest(
            query="what is rust",
            provider_options=SearchProviderOptions(exa=ExaSearchOptions(category="news")),
        ),
        SearchRequest(
            query="what is rust",
            provider_options=SearchProviderOptions(
                firecrawl=FirecrawlSearchOptions(sources=("news",))
            ),
        ),
        SearchRequest(
            query="what is rust",
            provider_options=SearchProviderOptions(
                firecrawl=FirecrawlSearchOptions(sources=(FirecrawlSource(type="news"),))
            ),
        ),
        SearchRequest(
            query="what is rust",
            provider_options=SearchProviderOptions(firecrawl=FirecrawlSearchOptions(tbs="qdr:d")),
        ),
        SearchRequest(
            query="what is rust",
            provider_options=SearchProviderOptions(
                tinyfish=TinyfishSearchOptions(domain_type="news")
            ),
        ),
        SearchRequest(
            query="what is rust",
            provider_options=SearchProviderOptions(
                tinyfish=TinyfishSearchOptions(recency_minutes=60)
            ),
        ),
        SearchRequest(
            query="what is rust",
            provider_options=SearchProviderOptions(tavily=TavilySearchParams(topic="news")),
        ),
        SearchRequest(
            query="what is rust",
            provider_options=SearchProviderOptions(tavily=TavilySearchParams(time_range="d")),
        ),
        SearchRequest(
            query="what is rust",
            provider_options=SearchProviderOptions(tavily=TavilySearchParams(days=1)),
        ),
        SearchRequest(
            query="what is rust",
            provider_options=SearchProviderOptions(you=YouSearchOptions(freshness="day")),
        ),
        SearchRequest(
            query="what is rust",
            provider_options=SearchProviderOptions(keenable=KeenableSearchOptions(mode="realtime")),
        ),
    ]
    for req in tight_requests:
        assert has_tight_recency_filter(req) is True
        cls = classify_query_heuristic(req.query, policy=policy, tight_recency=True)
        assert cls.category is CacheVolatilityTier.REALTIME
        assert cls.recommended_ttl_seconds == 0
        assert cls.cacheable is False
        assert resolve_search_ttl(CacheVolatilityTier.EVERGREEN, policy=policy, request=req) == 0

    # Weekly recency tightens evergreen query to DYNAMIC TTL (180s) without realtime bypass
    req_week = SearchRequest(
        query="what is quicksort algorithm",
        provider_options=SearchProviderOptions(tavily=TavilySearchParams(time_range="week")),
    )
    assert has_tight_recency_filter(req_week) is False
    assert resolve_search_ttl(CacheVolatilityTier.EVERGREEN, policy=policy, request=req_week) == 180

    # Monthly recency tightens evergreen query to SEMI_STATIC TTL (600s)
    req_month = SearchRequest(
        query="what is quicksort algorithm",
        provider_options=SearchProviderOptions(tavily=TavilySearchParams(time_range="month")),
    )
    assert (
        resolve_search_ttl(CacheVolatilityTier.EVERGREEN, policy=policy, request=req_month) == 600
    )

    # Plain evergreen search preserves full EVERGREEN TTL
    plain = SearchRequest(query="what is quicksort algorithm")
    assert has_tight_recency_filter(plain) is False
    assert resolve_search_ttl(CacheVolatilityTier.EVERGREEN, policy=policy, request=plain) == 604800


def test_refine_volatility_from_results_is_monotonic_and_enforces_ui09() -> None:
    policy = EffectiveCachePolicy(
        cache_enabled=True,
        cache_ttl_seconds=600,
        cache_ttl_dynamic_seconds=180,
        cache_ttl_evergreen_seconds=604800,
    )
    now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    evergreen = classify_query_heuristic("what is distributed consensus", policy=policy, now=now)
    assert evergreen.category is CacheVolatilityTier.EVERGREEN

    # Upgrade EVERGREEN -> DYNAMIC on 2 recent results (REG-07 pre-log refinement)
    recent_resp = _search_response(
        results=[
            SearchResult(
                title="Post 1",
                url="https://blog.example.com/1",
                snippet="Update",
                published_at=now - timedelta(hours=10),
            ),
            SearchResult(
                title="Post 2",
                url="https://blog.example.com/2",
                snippet="Update",
                published_at=now - timedelta(hours=20),
            ),
        ]
    )
    refined_dyn = refine_volatility_from_results(evergreen, recent_resp, policy=policy, now=now)
    assert refined_dyn.category is CacheVolatilityTier.DYNAMIC
    assert refined_dyn.recommended_ttl_seconds == 180
    assert refined_dyn.cacheable is True

    # Upgrade DYNAMIC -> REALTIME on breaking news timestamps (TTL 0, uncacheable)
    breaking_resp = _search_response(
        results=[
            SearchResult(
                title="Alert 1",
                url="https://www.reuters.com/tech/1",
                snippet="Breaking",
                published_at=now - timedelta(minutes=15),
            ),
            SearchResult(
                title="Alert 2",
                url="https://apnews.com/article/2",
                snippet="Breaking",
                published_at=now - timedelta(minutes=45),
            ),
        ]
    )
    refined_rt = refine_volatility_from_results(refined_dyn, breaking_resp, policy=policy, now=now)
    assert refined_rt.category is CacheVolatilityTier.REALTIME
    assert refined_rt.recommended_ttl_seconds == 0
    assert refined_rt.cacheable is False

    # Monotonic: never relaxes REALTIME or DYNAMIC back to EVERGREEN on old results
    old_resp = _search_response(
        results=[
            SearchResult(
                title="Old",
                url="https://docs.python.org/3/",
                snippet="Reference",
                published_at=datetime(2020, 1, 1, tzinfo=UTC),
            )
        ]
    )
    stale_rt_input = ClassificationResult(
        category=CacheVolatilityTier.REALTIME,
        sub_category="live",
        recommended_ttl_seconds=120,
        confidence=0.9,
        source=ClassifierBackendKind.HEURISTIC,
        reason="external non-zero realtime",
        cacheable=True,
    )
    kept_rt = refine_volatility_from_results(stale_rt_input, old_resp, policy=policy, now=now)
    assert kept_rt.category is CacheVolatilityTier.REALTIME
    assert kept_rt.recommended_ttl_seconds == 0
    assert kept_rt.cacheable is False

    kept_dyn = refine_volatility_from_results(refined_dyn, old_resp, policy=policy, now=now)
    assert kept_dyn.category is CacheVolatilityTier.DYNAMIC
    assert kept_dyn.recommended_ttl_seconds == 180

    # Keeps EVERGREEN unchanged when no fresh/news signals appear; survives malformed IPv6 URLs
    malformed_resp = _search_response(
        results=[
            SearchResult.model_construct(
                title="Weird",
                url="https://[::1/bad",  # type: ignore[arg-type]
                snippet="text",
                published_at=None,
                metadata={},
                sources=[],
            )
        ]
    )
    kept_ev = refine_volatility_from_results(evergreen, malformed_resp, policy=policy, now=now)
    assert kept_ev.category is CacheVolatilityTier.EVERGREEN
    assert kept_ev.recommended_ttl_seconds == 604800

    # Respects disabled policy ceiling even without volatility upgrade
    disabled = policy.model_copy(update={"cache_enabled": False})
    disabled_ev = refine_volatility_from_results(evergreen, old_resp, policy=disabled, now=now)
    assert disabled_ev.recommended_ttl_seconds == 0
    assert disabled_ev.cacheable is False


@pytest.mark.parametrize(
    ("url", "expected_tier"),
    [
        ("https://weather.com/weather/today/l/USNY0996", CacheVolatilityTier.REALTIME),
        ("https://example.com/live/world-cup", CacheVolatilityTier.REALTIME),
        ("https://example.com/ticker/AAPL", CacheVolatilityTier.REALTIME),
        ("https://finance.yahoo.com/quote/AAPL", CacheVolatilityTier.REALTIME),
        ("https://www.reuters.com/world/europe/story", CacheVolatilityTier.DYNAMIC),
        ("https://status.github.com/", CacheVolatilityTier.DYNAMIC),
        ("https://example.com/pricing", CacheVolatilityTier.DYNAMIC),
        ("https://example.com/changelog", CacheVolatilityTier.DYNAMIC),
        ("https://en.wikipedia.org/wiki/Quicksort", CacheVolatilityTier.EVERGREEN),
        ("https://www.rfc-editor.org/rfc/rfc9110", CacheVolatilityTier.EVERGREEN),
        ("https://example.com/docs/spec/v1", CacheVolatilityTier.EVERGREEN),
        ("https://docs.python.org/3/library/asyncio.html", CacheVolatilityTier.SEMI_STATIC),
        ("https://[::1/malformed-ipv6", CacheVolatilityTier.SEMI_STATIC),
    ],
)
def test_classify_fetch_url_volatility_covers_all_tiers_and_malformed_urls(
    url: str, expected_tier: CacheVolatilityTier
) -> None:
    policy = EffectiveCachePolicy(
        cache_enabled=True,
        fetch_cache_ttl_seconds=3600,
        cache_ttl_dynamic_seconds=180,
        cache_ttl_evergreen_seconds=604800,
    )
    res = classify_fetch_url_volatility(url, policy=policy)
    assert res.category is expected_tier
    assert res.recommended_ttl_seconds == resolve_fetch_ttl(expected_tier, policy=policy)
    assert res.cacheable is (expected_tier is not CacheVolatilityTier.REALTIME)


# ------------------------------------------- Stage 2 Lexical & Entity Guard


@pytest.mark.parametrize(
    ("q1", "q2", "expected"),
    [
        ("python 3.12 release features", "python 3.13 release features", False),
        ("v1.2.3-rc.1 changelog", "v1.2.3-rc.2 changelog", False),
        ("CVE-2026-1234 mitigation", "CVE-2026-9999 mitigation", False),
        ("cve-2026-1234 mitigation", "CVE-2026-1234 fix", True),
        ("disable sqlite wal mode", "enable sqlite wal mode", False),
        ("without redis caching", "with redis caching", False),
        ("site:docs.python.org asyncio", "site:realpython.com asyncio", False),
        ('"exact phrase" search', '"other phrase" search', False),
        ("HTTP 429 retry logic", "HTTP 503 retry logic", False),
        ("HTTP  429 retry logic", "HTTP429 retry guide", True),
        ("increase 50% throughput", "increase 50 throughput", False),
        ("fix ECONNREFUSED on redis", "fix ETIMEDOUT on redis", False),
        ("fix ECONNREFUSED on redis", "fix econnrefused on redis", True),
        ("fix ECONNREFUSED on redis", "fix connection issue on redis", False),
        ("2025 benchmark results", "2026 benchmark results", False),
        ("how does reciprocal rank fusion work", "explain reciprocal rank fusion", True),
        ("python 3.12 asyncio guide", "asyncio tutorial for python 3.12", True),
    ],
)
def test_passes_lexical_entity_guard(q1: str, q2: str, expected: bool) -> None:
    assert passes_lexical_entity_guard(q1, q2) is expected


# ---------------------------------------------- Response Cacheability Guards


def test_is_cacheable_search_response_enforces_quality_ttl_and_sensitivity_gates() -> None:
    clean = _search_response()
    assert is_cacheable_search_response(clean) is True
    assert is_cacheable_search_response(clean, ttl_seconds=300) is True

    # Rejects TTL <= 0
    assert is_cacheable_search_response(clean, ttl_seconds=0) is False
    assert is_cacheable_search_response(clean, ttl_seconds=-1) is False

    # Rejects empty results
    assert is_cacheable_search_response(_search_response(results=[])) is False

    # Rejects failure usage or all-failed waterfall; allows fallback where one provider succeeded
    assert is_cacheable_search_response(_search_response(usage_status=UsageStatus.FAILURE)) is False
    assert (
        is_cacheable_search_response(
            _search_response(
                waterfall=[ProviderTraceItem(provider="exa", status="error", error="timeout")]
            )
        )
        is False
    )
    assert (
        is_cacheable_search_response(
            _search_response(
                waterfall=[
                    ProviderTraceItem(provider="exa", status="error", error="timeout"),
                    ProviderTraceItem(provider="brave", status="success", results_count=5),
                ]
            )
        )
        is True
    )

    # Rejects PII/secret in response.query
    assert (
        is_cacheable_search_response(_search_response(query="profile for jane@example.com"))
        is False
    )

    # Rejects internal/private result URLs and leaked tokens in snippets
    assert (
        is_cacheable_search_response(
            _search_response(
                results=[
                    SearchResult(
                        title="Admin",
                        url="http://10.0.0.5/dashboard",
                        snippet="internal service",
                    )
                ]
            )
        )
        is False
    )
    assert (
        is_cacheable_search_response(
            _search_response(
                results=[
                    SearchResult(
                        title="Leak",
                        url="https://example.com/leak",
                        snippet="token sk-proj-abcdefghijklmnopqrstuvwxyz123456",
                    )
                ]
            )
        )
        is False
    )

    # Rejects soft-blocked / CAPTCHA snippets or titles; allows blank snippet with clean title
    assert (
        is_cacheable_search_response(
            _search_response(
                results=[
                    SearchResult(
                        title="Attention Required! | Cloudflare",
                        url="https://example.com/blocked",
                        snippet="Please enable JavaScript and cookies to continue",
                    )
                ]
            )
        )
        is False
    )
    assert (
        is_cacheable_search_response(
            _search_response(
                results=[
                    SearchResult(title="Clean title only", url="https://example.com/ok", snippet="")
                ]
            )
        )
        is True
    )
    # Allows public contact email in snippet (matching SEC-06 scrubber policy)
    assert (
        is_cacheable_search_response(
            _search_response(
                results=[
                    SearchResult(
                        title="Contact",
                        url="https://example.com/contact",
                        snippet="Reach support@example.com for docs help",
                    )
                ]
            )
        )
        is True
    )


def test_is_cacheable_fetch_response_enforces_quality_ttl_and_sensitivity_gates() -> None:
    clean = _fetch_response()
    assert is_cacheable_fetch_response(clean) is True
    assert is_cacheable_fetch_response(clean, ttl_seconds=3600) is True

    # Rejects TTL <= 0 and failed usage
    assert is_cacheable_fetch_response(clean, ttl_seconds=0) is False
    assert is_cacheable_fetch_response(clean, ttl_seconds=-5) is False
    assert is_cacheable_fetch_response(_fetch_response(usage_status=UsageStatus.FAILURE)) is False

    # Rejects empty content and soft-blocked / CAPTCHA HTML
    assert is_cacheable_fetch_response(_fetch_response(content="   \n  ")) is False
    assert (
        is_cacheable_fetch_response(
            _fetch_response(
                title="Just a moment...",
                content="Checking your browser before accessing via Cloudflare.",
            )
        )
        is False
    )

    # Rejects private/internal URLs and leaked credentials in title or body
    assert (
        is_cacheable_fetch_response(_fetch_response(url="http://127.0.0.1:8080/metrics")) is False
    )
    assert (
        is_cacheable_fetch_response(
            _fetch_response(
                content=(
                    "Authorization: Bearer "
                    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTYifQ.abcdefghijklmnop"
                )
            )
        )
        is False
    )
    assert (
        is_cacheable_fetch_response(
            _fetch_response(title="AKIAIOSFODNN7EXAMPLE config", content="Normal body content")
        )
        is False
    )


# ------------------------------------ Non-Mutating Slicing & Provenance Stamp


def test_slice_search_and_fetch_response_never_mutate_original_objects() -> None:
    now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    cached_at = now - timedelta(seconds=30)
    original_search = stamp_search_cache_info(
        _search_response(total_results=42),
        cached=True,
        tier=CacheHitTier.EXACT,
        now=now,
        cached_at=cached_at,
        ttl_seconds=300,
        category=CacheVolatilityTier.SEMI_STATIC,
    )
    snapshot_search = deepcopy(original_search.model_dump())

    sliced = slice_search_response(original_search, limit=2)
    assert len(sliced.results) == 2
    assert [r.title for r in sliced.results] == ["Result 0", "Result 1"]
    assert sliced.total_results == 42
    assert sliced.cache is not None
    assert sliced.cache.cached_item_count == 2
    assert sliced.cache.live_item_count == 0

    # Mutating sliced result metadata/list must NOT touch cached original
    sliced.results[0].metadata["mutated"] = True
    sliced.results[0].sources.append("mutated")
    sliced.results.clear()
    assert len(original_search.results) == 5
    assert original_search.model_dump() == snapshot_search

    # Non-truncating slice also returns a safe non-aliasing copy
    same_len = slice_search_response(original_search, limit=10)
    assert len(same_len.results) == 5
    same_len.results[0].metadata["other"] = 1
    assert original_search.model_dump() == snapshot_search

    # Slicing an unstamped response preserves cache=None without mutating input
    unstamped = _search_response()
    unstamped_sliced = slice_search_response(unstamped, limit=2)
    assert len(unstamped_sliced.results) == 2
    assert unstamped_sliced.cache is None
    assert len(unstamped.results) == 5

    with pytest.raises(ValueError, match="non-negative"):
        slice_search_response(original_search, limit=-1)

    # Fetch slicing preserves original content and metadata completely
    original_fetch = _fetch_response(content="X" * 400, metadata={"etag": '"v2"'})
    snapshot_fetch = deepcopy(original_fetch.model_dump())
    sliced_fetch = slice_fetch_response(original_fetch, max_chars=120)
    assert len(sliced_fetch.document.content) == 120
    assert sliced_fetch.document.metadata["truncated"] is True
    assert sliced_fetch.document.metadata["etag"] == '"v2"'
    sliced_fetch.document.metadata["extra"] = "bad"
    assert original_fetch.model_dump() == snapshot_fetch
    assert "truncated" not in original_fetch.document.metadata

    # No-op fetch slice also does not alias original metadata
    full_fetch = slice_fetch_response(original_fetch, max_chars=None)
    full_fetch.document.metadata["extra"] = "bad"
    assert original_fetch.model_dump() == snapshot_fetch

    with pytest.raises(ValueError, match="non-negative"):
        slice_fetch_response(original_fetch, max_chars=-1)


def test_stamp_search_and_fetch_cache_info_provenance_modes_and_invariants() -> None:
    now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    cached_at = now - timedelta(seconds=45)
    raw_search = _search_response()
    raw_search_before = deepcopy(raw_search.model_dump())

    # Semantic hit stamps both response and every item without mutating input
    hit = stamp_search_cache_info(
        raw_search,
        cached=True,
        tier=CacheHitTier.SEMANTIC,
        now=now,
        cached_at=cached_at,
        ttl_seconds=300,
        category=CacheVolatilityTier.EVERGREEN,
        similarity=0.94,
        matched_query="original query",
        estimated_savings_usd=Decimal("0.005"),
        bypass_reason="ignored_on_hit",
        model_inference_ms=4.2,
    )
    assert raw_search.model_dump() == raw_search_before
    assert hit.cache is not None
    assert hit.cache.cached is True
    assert hit.cache.tier is CacheHitTier.SEMANTIC
    assert hit.cache.age_seconds == 45
    assert hit.cache.cached_at == cached_at
    assert hit.cache.ttl_seconds == 300
    assert hit.cache.category is CacheVolatilityTier.EVERGREEN
    assert hit.cache.similarity == 0.94
    assert hit.cache.matched_query == "original query"
    assert hit.cache.estimated_savings_usd == Decimal("0.005")
    assert hit.cache.bypass_reason is None
    assert hit.cache.model_inference_ms == 4.2
    assert hit.cache.cached_item_count == 5
    assert hit.cache.live_item_count == 0
    assert all(
        item.cache is not None
        and item.cache.cached is True
        and item.cache.tier is CacheHitTier.SEMANTIC
        and item.cache.age_seconds == 45
        and item.cache.similarity == 0.94
        and item.cache.matched_query == "original query"
        for item in hit.results
    )

    # Miss strips hit-only fields (cached_at, age, similarity, matched_query, savings)
    miss = stamp_search_cache_info(
        raw_search,
        cached=False,
        tier=CacheHitTier.MISS,
        now=now,
        cached_at=cached_at,
        ttl_seconds=180,
        category=CacheVolatilityTier.DYNAMIC,
        similarity=0.9,
        matched_query="should be cleared",
        estimated_savings_usd=Decimal("0.01"),
    )
    assert miss.cache is not None
    assert miss.cache.cached is False
    assert miss.cache.tier is CacheHitTier.MISS
    assert miss.cache.cached_at is None
    assert miss.cache.age_seconds is None
    assert miss.cache.similarity is None
    assert miss.cache.matched_query is None
    assert miss.cache.estimated_savings_usd is None
    assert miss.cache.cached_item_count == 0
    assert miss.cache.live_item_count == 5
    assert all(
        item.cache is not None and item.cache.cached is False and item.cache.tier is None
        for item in miss.results
    )

    # CacheMode.LIVE defaults bypass_reason on BYPASS; explicit bypass_reason wins
    live_bypass = stamp_search_cache_info(
        raw_search,
        cached=False,
        tier=CacheHitTier.BYPASS,
        now=now,
        cache_mode=CacheMode.LIVE,
    )
    assert live_bypass.cache is not None
    assert live_bypass.cache.bypass_reason == "cache_mode_live"

    zdr_bypass = stamp_search_cache_info(
        raw_search,
        cached=False,
        tier=CacheHitTier.BYPASS,
        now=now,
        bypass_reason="compliance:zdr",
        cache_mode=CacheMode.LIVE,
    )
    assert zdr_bypass.cache is not None
    assert zdr_bypass.cache.bypass_reason == "compliance:zdr"

    # Fetch hit and bypass stamping (including naive timestamp normalization)
    raw_fetch = _fetch_response()
    raw_fetch_before = deepcopy(raw_fetch.model_dump())
    fetch_hit = stamp_fetch_cache_info(
        raw_fetch,
        cached=True,
        tier=CacheHitTier.URL,
        now=datetime(2026, 12, 10, 12, 0, 45),
        cached_at=datetime(2026, 12, 10, 12, 0, 0),
        ttl_seconds=3600,
        category=CacheVolatilityTier.SEMI_STATIC,
        estimated_savings_usd=Decimal("0.002"),
        etag='"v1"',
    )
    assert raw_fetch.model_dump() == raw_fetch_before
    assert fetch_hit.cache is not None
    assert fetch_hit.cache.cached is True
    assert fetch_hit.cache.tier is CacheHitTier.URL
    assert fetch_hit.cache.age_seconds == 45
    assert fetch_hit.cache.cached_item_count == 1
    assert fetch_hit.cache.live_item_count == 0
    assert fetch_hit.cache.etag == '"v1"'

    fetch_bypass = stamp_fetch_cache_info(
        raw_fetch,
        cached=False,
        tier=CacheHitTier.BYPASS,
        now=now,
        cache_mode=CacheMode.LIVE,
    )
    assert fetch_bypass.cache is not None
    assert fetch_bypass.cache.cached is False
    assert fetch_bypass.cache.cached_item_count == 0
    assert fetch_bypass.cache.live_item_count == 1
    assert fetch_bypass.cache.bypass_reason == "cache_mode_live"

    # Contradictory tier/cached/mode combinations fail closed with ValueError
    with pytest.raises(ValueError, match="hit tier"):
        stamp_search_cache_info(raw_search, cached=True, tier=CacheHitTier.MISS, now=now)
    with pytest.raises(ValueError, match="MISS or BYPASS"):
        stamp_search_cache_info(raw_search, cached=False, tier=CacheHitTier.EXACT, now=now)
    with pytest.raises(ValueError, match="LIVE"):
        stamp_fetch_cache_info(
            raw_fetch,
            cached=True,
            tier=CacheHitTier.URL,
            now=now,
            cache_mode=CacheMode.LIVE,
        )


# ---------------------------------------------- Linear-Time ReDoS Regression


def test_volatility_and_lexical_regexes_run_linear_time_on_50kb_adversarial_inputs() -> None:
    policy = EffectiveCachePolicy()
    adversarial_payloads = [
        "1." + "0." * 25_000 + "a",
        "1.0-" + "a." * 25_000 + "!",
        "1.0-" + "." * 50_000 + "!",
        "9" * 50_000 + "_",
        '"' + "a" * 50_000,
        "HTTP" + " " * 50_000 + "x",
        "best " + "a" * 50_000 + " 2026",
        "site:" + "x" * 50_000,
        "ERR_" + "A" * 50_000 + "!",
        "today " * 8_000,
        "https://example.com/" + "a/" * 25_000,
    ]
    for payload in adversarial_payloads:
        t0 = time.perf_counter()
        classify_query_heuristic(payload, policy=policy)
        passes_lexical_entity_guard(payload, "baseline query")
        classify_fetch_url_volatility(payload, policy=policy)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert elapsed_ms < 50.0, f"Adversarial input took {elapsed_ms:.1f} ms"
