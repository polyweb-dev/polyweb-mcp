"""Unit tests for cache volatility heuristics, TTL clamping, freshness, and lexical guard."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest

import polyweb.services.cache_volatility as cache_volatility_module
from polyweb.models.cache import (
    CacheVolatilityTier,
    ClassificationResult,
    ClassifierBackendKind,
    EffectiveCachePolicy,
)
from polyweb.models.contracts import SearchRequest, SearchResponse, SearchResult
from polyweb.models.provider_options import (
    BraveSearchOptions,
    ExaSearchOptions,
    FirecrawlSearchOptions,
    FirecrawlSource,
    KeenableSearchOptions,
    SearchProviderOptions,
    SerperSearchOptions,
    TinyfishSearchOptions,
    YouSearchOptions,
)
from polyweb.models.tavily import TavilySearchParams
from polyweb.services.cache_volatility import (
    classify_fetch_url_volatility,
    classify_query_heuristic,
    has_tight_recency_filter,
    is_entry_fresh,
    passes_lexical_entity_guard,
    refine_volatility_from_results,
    resolve_fetch_ttl,
    resolve_search_tier,
    resolve_search_ttl,
    ttl_for_volatility,
)


def _search_response(
    *,
    query: str = "qdrant hnsw guide",
    results: list[SearchResult] | None = None,
) -> SearchResponse:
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
        provider_metadata={"vendor_id": "abc"},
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

    # Exact integer timedelta preserves 1-microsecond precision over multi-year spans (m2)
    long_cap = 1_000_000_000  # ~31.7 years; float total_seconds() loses microsecond precision
    far_expires = created + timedelta(seconds=long_cap + 60)
    assert is_entry_fresh(
        created_at=created,
        expires_at=far_expires,
        now=created + timedelta(seconds=long_cap),
        caller_max_age_seconds=long_cap,
    )
    assert not is_entry_fresh(
        created_at=created,
        expires_at=far_expires,
        now=created + timedelta(seconds=long_cap, microseconds=1),
        caller_max_age_seconds=long_cap,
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
        ("best C++ compiler 2026", CacheVolatilityTier.DYNAMIC),
        ("best python/rust framework 2026", CacheVolatilityTier.DYNAMIC),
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
            provider_options=SearchProviderOptions(firecrawl=FirecrawlSearchOptions(tbs="qdr:s")),
        ),
        SearchRequest(
            query="what is rust",
            provider_options=SearchProviderOptions(firecrawl=FirecrawlSearchOptions(tbs="qdr:n")),
        ),
        SearchRequest(
            query="what is rust",
            provider_options=SearchProviderOptions(firecrawl=FirecrawlSearchOptions(tbs="qdr:s10")),
        ),
        SearchRequest(
            query="what is rust",
            provider_options=SearchProviderOptions(firecrawl=FirecrawlSearchOptions(tbs="qdr:n30")),
        ),
        SearchRequest(
            query="what is rust",
            provider_options=SearchProviderOptions(firecrawl=FirecrawlSearchOptions(tbs="qdr:h2")),
        ),
        SearchRequest(
            query="what is rust",
            provider_options=SearchProviderOptions(firecrawl=FirecrawlSearchOptions(tbs="qdr:d1")),
        ),
        SearchRequest(
            query="what is rust",
            provider_options=SearchProviderOptions(
                firecrawl=FirecrawlSearchOptions(
                    sources=(FirecrawlSource(type="web", tbs="qdr:d"),)
                )
            ),
        ),
        SearchRequest(
            query="what is rust",
            provider_options=SearchProviderOptions(
                firecrawl=FirecrawlSearchOptions(
                    tbs="qdr:m",
                    sources=(FirecrawlSource(type="web", tbs="qdr:h2"),),
                )
            ),
        ),
        SearchRequest(
            query="what is rust",
            provider_options=SearchProviderOptions(
                brave=BraveSearchOptions(result_filter=("news",))
            ),
        ),
        SearchRequest(
            query="what is rust",
            provider_options=SearchProviderOptions(
                brave=BraveSearchOptions(result_filter=("web", "news"))
            ),
        ),
        SearchRequest(
            query="what is rust",
            provider_options=SearchProviderOptions(you=YouSearchOptions(livecrawl="news")),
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
            provider_options=SearchProviderOptions(
                tavily=TavilySearchParams(topic="finance", time_range="day")
            ),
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

    # Weekly recency and per-source / finance options tighten evergreen query to DYNAMIC (180s)
    req_week = SearchRequest(
        query="what is quicksort algorithm",
        provider_options=SearchProviderOptions(tavily=TavilySearchParams(time_range="week")),
    )
    assert has_tight_recency_filter(req_week) is False
    assert resolve_search_ttl(CacheVolatilityTier.EVERGREEN, policy=policy, request=req_week) == 180

    req_fc_src_week = SearchRequest(
        query="what is quicksort algorithm",
        provider_options=SearchProviderOptions(
            firecrawl=FirecrawlSearchOptions(sources=(FirecrawlSource(type="web", tbs="qdr:w2"),))
        ),
    )
    assert has_tight_recency_filter(req_fc_src_week) is False
    assert (
        resolve_search_ttl(CacheVolatilityTier.EVERGREEN, policy=policy, request=req_fc_src_week)
        == 180
    )

    req_tavily_finance = SearchRequest(
        query="what is quicksort algorithm",
        provider_options=SearchProviderOptions(tavily=TavilySearchParams(topic="finance")),
    )
    assert has_tight_recency_filter(req_tavily_finance) is False
    assert (
        resolve_search_ttl(CacheVolatilityTier.EVERGREEN, policy=policy, request=req_tavily_finance)
        == 180
    )

    # Monthly recency (including parameterized Firecrawl qdr:m3) tightens evergreen to SEMI_STATIC
    req_month = SearchRequest(
        query="what is quicksort algorithm",
        provider_options=SearchProviderOptions(tavily=TavilySearchParams(time_range="month")),
    )
    assert (
        resolve_search_ttl(CacheVolatilityTier.EVERGREEN, policy=policy, request=req_month) == 600
    )
    req_fc_m3 = SearchRequest(
        query="what is quicksort algorithm",
        provider_options=SearchProviderOptions(firecrawl=FirecrawlSearchOptions(tbs="qdr:m3")),
    )
    assert (
        resolve_search_ttl(CacheVolatilityTier.EVERGREEN, policy=policy, request=req_fc_m3) == 600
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

    # B1 regression: upgrading tier NEVER resurrects cacheable=False or raises TTL
    uncacheable_ev = ClassificationResult(
        category=CacheVolatilityTier.EVERGREEN,
        sub_category="systemone",
        recommended_ttl_seconds=0,
        confidence=0.9,
        source=ClassifierBackendKind.SYSTEMONE_HTTP,
        reason="external uncacheable decision",
        cacheable=False,
    )
    refined_uncacheable = refine_volatility_from_results(
        uncacheable_ev, recent_resp, policy=policy, now=now
    )
    assert refined_uncacheable.category is CacheVolatilityTier.DYNAMIC
    assert refined_uncacheable.recommended_ttl_seconds == 0
    assert refined_uncacheable.cacheable is False
    assert refined_uncacheable.source is ClassifierBackendKind.SYSTEMONE_HTTP

    uncacheable_nonzero = uncacheable_ev.model_copy(update={"recommended_ttl_seconds": 300})
    refined_uncacheable_nonzero = refine_volatility_from_results(
        uncacheable_nonzero, recent_resp, policy=policy, now=now
    )
    assert refined_uncacheable_nonzero.category is CacheVolatilityTier.DYNAMIC
    assert refined_uncacheable_nonzero.recommended_ttl_seconds == 0
    assert refined_uncacheable_nonzero.cacheable is False

    kept_uncacheable = refine_volatility_from_results(
        uncacheable_nonzero, old_resp, policy=policy, now=now
    )
    assert kept_uncacheable.category is CacheVolatilityTier.EVERGREEN
    assert kept_uncacheable.recommended_ttl_seconds == 0
    assert kept_uncacheable.cacheable is False

    short_semi = uncacheable_ev.model_copy(
        update={
            "category": CacheVolatilityTier.SEMI_STATIC,
            "recommended_ttl_seconds": 60,
            "cacheable": True,
        }
    )
    refined_short = refine_volatility_from_results(short_semi, recent_resp, policy=policy, now=now)
    assert refined_short.category is CacheVolatilityTier.DYNAMIC
    assert refined_short.recommended_ttl_seconds == 60
    assert refined_short.cacheable is True

    refined_short_rt = refine_volatility_from_results(
        short_semi, breaking_resp, policy=policy, now=now
    )
    assert refined_short_rt.category is CacheVolatilityTier.REALTIME
    assert refined_short_rt.recommended_ttl_seconds == 0
    assert refined_short_rt.cacheable is False


@pytest.mark.parametrize(
    ("url", "expected_tier"),
    [
        ("https://weather.com/weather/today/l/USNY0996", CacheVolatilityTier.REALTIME),
        ("https://example.com/live/world-cup", CacheVolatilityTier.REALTIME),
        ("https://example.com/ticker/AAPL", CacheVolatilityTier.REALTIME),
        ("https://finance.yahoo.com/quote/AAPL", CacheVolatilityTier.REALTIME),
        ("https://www.reuters.com/world/europe/story", CacheVolatilityTier.DYNAMIC),
        ("https://status.github.com/", CacheVolatilityTier.DYNAMIC),
        ("https://news.ycombinator.com/item?id=1", CacheVolatilityTier.DYNAMIC),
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
        ("not cached response", "cached response", False),
        ("no retry policy", "retry policy", False),
        ("never expire cache", "expire cache", False),
        ("except localhost traffic", "localhost traffic", False),
        ("exclude vendor domains", "vendor domains", False),
        ("site:docs.python.org asyncio", "site:realpython.com asyncio", False),
        ('"exact phrase" search', '"other phrase" search', False),
        ("\u201cexact phrase\u201d search", '"exact phrase" search', True),
        ("\u201cexact phrase\u201d search", '"other phrase" search', False),
        ("HTTP 429 retry logic", "HTTP 503 retry logic", False),
        ("HTTP 429 retry logic", "HTTP 404 retry logic", False),
        ("HTTP  429 retry logic", "HTTP429 retry guide", True),
        ("ERR_CONNECTION_REFUSED fix", "ERR_TIMED_OUT fix", False),
        ("0x1f status code", "0x2f status code", False),
        # M1: negated search operators
        ("-site:reddit.com rust", "site:reddit.com rust", False),
        ("-site:reddit.com rust", "-site:reddit.com guide", True),
        ("-filetype:pdf rust", "filetype:pdf rust", False),
        # M1: digit-bearing alphanumeric tokens & long dotted versions & NFKC
        ("react v18 migration", "react v19 migration", False),
        ("gpt4 benchmarks", "gpt5 benchmarks", False),
        ("ipv4 routing", "ipv6 routing", False),
        ("sha256 hash", "sha512 hash", False),
        ("rfc9110 spec", "rfc7231 spec", False),
        ("5ms latency", "50ms latency", False),
        ("10gb ram", "64gb ram", False),
        ("100_000 rows", "200_000 rows", False),
        ("python 1.2.3.4.5.6.7", "python 1.2.3.4.5.6.8", False),
        ("python \uff13.\uff11\uff12 asyncio guide", "asyncio tutorial for python 3.12", True),
        ("python \uff13.\uff11\uff12 release", "python \uff13.\uff11\uff13 release", False),
        # M1: single-character entity tokens (a/i excluded as articles/pronouns)
        ("c compiler", "r compiler", False),
        ("vitamin c benefits", "vitamin d benefits", False),
        ("python a", "python b", False),
        ("a python tutorial", "python tutorial", True),
        ("i need python help", "need python help", True),
        ("python's asyncio guide", "python asyncio guide", True),
        ("what is big-o notation", "big o notation explanation", True),
        # M1: negation contractions (straight & curly apostrophes)
        ("don't use redis", "use redis", False),
        ("don\u2019t use redis", "use redis", False),
        ("don\u2019t use redis", "don't use redis cache", True),
        ("doesn't support tls", "supports tls", False),
        ("didn't compile", "compiled", False),
        ("can't connect to postgres", "connect to postgres", False),
        ("cannot connect to postgres", "connect to postgres", False),
        ("won't start", "starts", False),
        ("isn't thread safe", "is thread safe", False),
        ("aren't compatible", "are compatible", False),
        ("wasn't cached", "was cached", False),
        ("weren't indexed", "were indexed", False),
        ("shouldn't retry", "should retry", False),
        ("wouldn't fail", "would fail", False),
        ("couldn't bind", "could bind", False),
        ("haven't migrated", "have migrated", False),
        ("hasn't expired", "has expired", False),
        ("hadn't flushed", "had flushed", False),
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


def test_cache_volatility_module_exports_and_public_surface() -> None:
    expected_exports = [
        "classify_fetch_url_volatility",
        "classify_query_heuristic",
        "has_tight_recency_filter",
        "is_entry_fresh",
        "passes_lexical_entity_guard",
        "refine_volatility_from_results",
        "resolve_fetch_ttl",
        "resolve_search_tier",
        "resolve_search_ttl",
        "ttl_for_volatility",
    ]
    assert cache_volatility_module.__all__ == expected_exports
    for deferred_name in (
        "is_cacheable_fetch_response",
        "is_cacheable_search_response",
        "slice_fetch_response",
        "slice_search_response",
        "stamp_fetch_cache_info",
        "stamp_search_cache_info",
    ):
        assert not hasattr(cache_volatility_module, deferred_name)
    for alias in ("_T", "_H", "_P", "_C", "_S", "_F", "_W", "_WORD_SRC"):
        assert not hasattr(cache_volatility_module, alias)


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
        "best " * 10_000,
        "site:" + "x" * 50_000,
        "ERR_" + "A" * 50_000 + "!",
        "today " * 8_000,
        "https://example.com/" + "a/" * 25_000,
        "-site:" * 8_000,
        "don't " * 8_000,
        "a'" * 25_000,
        "v1." + "2." * 25_000,
    ]
    for payload in adversarial_payloads:
        t0 = time.perf_counter()
        classify_query_heuristic(payload, policy=policy)
        passes_lexical_entity_guard(payload, "baseline query")
        classify_fetch_url_volatility(payload, policy=policy)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert elapsed_ms < 50.0, f"Adversarial input took {elapsed_ms:.1f} ms"


def test_serper_verticals_and_tbs_volatility_classification() -> None:
    policy = EffectiveCachePolicy(
        cache_enabled=True,
        cache_ttl_seconds=600,
        cache_ttl_dynamic_seconds=180,
        cache_ttl_evergreen_seconds=604800,
    )
    # news or tight tbs (qdr:h, qdr:d) -> REALTIME (0s)
    for opts in (
        SerperSearchOptions(search_type="news"),
        SerperSearchOptions(search_type="search", tbs="qdr:h"),
        SerperSearchOptions(search_type="scholar", tbs="qdr:d"),
    ):
        req = SearchRequest(
            query="distributed systems",
            provider_options=SearchProviderOptions(serper=opts),
        )
        assert has_tight_recency_filter(req) is True
        assert resolve_search_ttl(CacheVolatilityTier.EVERGREEN, policy=policy, request=req) == 0

    # shopping or tbs (qdr:w, qdr:m) -> DYNAMIC (180s)
    for opts in (
        SerperSearchOptions(search_type="shopping"),
        SerperSearchOptions(search_type="search", tbs="qdr:w"),
        SerperSearchOptions(search_type="search", tbs="qdr:m"),
    ):
        req = SearchRequest(
            query="what is quicksort",
            provider_options=SearchProviderOptions(serper=opts),
        )
        assert has_tight_recency_filter(req) is False
        assert resolve_search_ttl(CacheVolatilityTier.EVERGREEN, policy=policy, request=req) == 180

    # places / maps -> SEMI_STATIC (600s)
    for st in ("places", "maps"):
        req = SearchRequest(
            query="what is coffee",
            provider_options=SearchProviderOptions(serper=SerperSearchOptions(search_type=st)),
        )
        assert resolve_search_ttl(CacheVolatilityTier.EVERGREEN, policy=policy, request=req) == 600

    # scholar / patents -> EVERGREEN (604800s) unless overridden by live/dynamic query or tight tbs
    for st in ("scholar", "patents"):
        req = SearchRequest(
            query="distributed consensus",
            provider_options=SearchProviderOptions(serper=SerperSearchOptions(search_type=st)),
        )
        assert (
            resolve_search_tier(CacheVolatilityTier.SEMI_STATIC, request=req)
            is CacheVolatilityTier.EVERGREEN
        )
        assert (
            resolve_search_ttl(CacheVolatilityTier.SEMI_STATIC, policy=policy, request=req)
            == 604800
        )
        assert (
            resolve_search_tier(CacheVolatilityTier.REALTIME, request=req)
            is CacheVolatilityTier.REALTIME
        )
        assert (
            resolve_search_tier(CacheVolatilityTier.DYNAMIC, request=req)
            is CacheVolatilityTier.DYNAMIC
        )
        assert resolve_search_ttl(CacheVolatilityTier.REALTIME, policy=policy, request=req) == 0
        assert resolve_search_ttl(CacheVolatilityTier.DYNAMIC, policy=policy, request=req) == 180
