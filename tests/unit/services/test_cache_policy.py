"""Unit tests for pure cache policy rules, canonical keys, bypasses, and Stage 2 guards."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from polyweb.models.cache import (
    CacheHitTier,
    CacheScope,
    CacheVolatilityTier,
    EffectiveCachePolicy,
)
from polyweb.models.contracts import (
    FetchedDocument,
    FetchRequest,
    FetchResponse,
    RoutingPreference,
    SearchRequest,
    SearchResponse,
    SearchResult,
)
from polyweb.models.provider_options import (
    BraveSearchOptions,
    ExaContentsOptions,
    ExaFetchOptions,
    ExaSearchOptions,
    FetchProviderOptions,
    FirecrawlFetchOptions,
    FirecrawlProfile,
    FirecrawlScrapeOptions,
    FirecrawlSearchOptions,
    KeenableFetchOptions,
    ParallelExtractSettings,
    ParallelFetchOptions,
    ParallelFetchPolicy,
    ParallelSearchOptions,
    ParallelSearchSettings,
    SearchProviderOptions,
    TinyfishFetchOptions,
    TinyfishSearchOptions,
    YouExtractionOptions,
    YouSearchOptions,
)
from polyweb.models.tavily import TavilySearchParams
from polyweb.services.cache_policy import (
    classify_query_heuristic,
    document_fetch_key,
    embedding_fingerprint,
    evaluate_fetch_policy,
    evaluate_search_policy,
    exact_search_key,
    fetch_extraction_profile_hash,
    is_cacheable_fetch_response,
    is_cacheable_search_response,
    normalize_query,
    passes_lexical_entity_guard,
    resolve_scope_keys,
    search_context_hash,
    slice_fetch_response,
    slice_search_response,
    stamp_fetch_cache_info,
    stamp_search_cache_info,
)


def test_query_normalization_and_context_hash_isolate_shape_routing_and_strip_bypasses() -> None:
    assert normalize_query("  What IS   Qdrant HNSW?? ") == "what is qdrant hnsw"
    req_5 = SearchRequest(query="qdrant", limit=5, domains=("b.com", "a.com"), language="EN")
    req_10 = SearchRequest(query="qdrant", limit=10, domains=("a.com", "b.com"), language="en")
    assert search_context_hash(req_5, provider_key="exa") == search_context_hash(
        req_10, provider_key="exa"
    )
    assert search_context_hash(req_5, provider_key="exa") != search_context_hash(
        req_5, provider_key="tavily"
    )
    # Unified context hash isolates extra_bundles and binding_id (fixes L2 cross-hit)
    b1, b2 = uuid4(), uuid4()
    req_extra = SearchRequest(query="qdrant", extra_bundles=True)
    assert search_context_hash(req_5, provider_key="exa") != search_context_hash(
        req_extra, provider_key="exa"
    )
    req_b1 = SearchRequest(query="qdrant", routing=RoutingPreference(binding_id=b1))
    req_b2 = SearchRequest(query="qdrant", routing=RoutingPreference(binding_id=b2))
    assert search_context_hash(req_b1, provider_key="exa") != search_context_hash(
        req_b2, provider_key="exa"
    )
    # Bypass-only search options strip cleanly and prune empty wrapper dicts so they
    # hash identically to provider_options=None
    req_none = SearchRequest(query="qdrant")
    req_brave_bypass = SearchRequest(
        query="qdrant",
        provider_options=SearchProviderOptions(brave=BraveSearchOptions(no_cache=True)),
    )
    req_exa_bypass = SearchRequest(
        query="qdrant",
        provider_options=SearchProviderOptions(
            exa=ExaSearchOptions(contents=ExaContentsOptions(max_age_hours=0))
        ),
    )
    req_par_bypass = SearchRequest(
        query="qdrant",
        provider_options=SearchProviderOptions(
            parallel=ParallelSearchOptions(
                advanced_settings=ParallelSearchSettings(
                    fetch_policy=ParallelFetchPolicy(disable_cache_fallback=True)
                )
            )
        ),
    )
    assert search_context_hash(req_none, provider_key="brave") == search_context_hash(
        req_brave_bypass, provider_key="brave"
    )
    assert search_context_hash(req_none, provider_key="exa") == search_context_hash(
        req_exa_bypass, provider_key="exa"
    )
    assert search_context_hash(req_none, provider_key="parallel") == search_context_hash(
        req_par_bypass, provider_key="parallel"
    )
    # Fetch extraction profile hash isolates pinned binding_id and strips Parallel/Keenable/
    # Firecrawl bypass-only flags down to exact equality with provider_options=None
    f_none = FetchRequest(url="https://example.com")
    f_b1 = FetchRequest(url="https://example.com", routing=RoutingPreference(binding_id=b1))
    f_b2 = FetchRequest(url="https://example.com", routing=RoutingPreference(binding_id=b2))
    assert fetch_extraction_profile_hash(f_b1, provider_key="exa") != fetch_extraction_profile_hash(
        f_b2, provider_key="exa"
    )
    f_par_bypass = FetchRequest(
        url="https://example.com",
        provider_options=FetchProviderOptions(
            parallel=ParallelFetchOptions(
                advanced_settings=ParallelExtractSettings(
                    fetch_policy=ParallelFetchPolicy(
                        max_age_seconds=600, disable_cache_fallback=True
                    )
                )
            )
        ),
    )
    f_keen_bypass = FetchRequest(
        url="https://example.com",
        provider_options=FetchProviderOptions(keenable=KeenableFetchOptions(live=True)),
    )
    assert fetch_extraction_profile_hash(
        f_none, provider_key="parallel"
    ) == fetch_extraction_profile_hash(f_par_bypass, provider_key="parallel")
    assert fetch_extraction_profile_hash(
        f_none, provider_key="keenable"
    ) == fetch_extraction_profile_hash(f_keen_bypass, provider_key="keenable")


def test_embedding_fingerprint_isolates_model_and_dimensions() -> None:
    fp1 = embedding_fingerprint(model_id="jinaai/jina-embeddings-v2-small-en", dimensions=512)
    fp2 = embedding_fingerprint(model_id="jinaai/jina-embeddings-v2-small-en", dimensions=384)
    fp3 = embedding_fingerprint(model_id="Snowflake/snowflake-arctic-embed-xs", dimensions=384)
    assert fp1 is not None and fp2 is not None and fp3 is not None
    assert len({fp1, fp2, fp3}) == 3
    assert embedding_fingerprint(model_id=None, dimensions=512) is None


def test_scope_resolution_supports_project_account_and_private_write() -> None:
    acct, proj = uuid4(), uuid4()
    assert resolve_scope_keys(scope=CacheScope.PROJECT, account_id=acct, project_id=proj) == (
        (f"project:{acct}:{proj}",),
        f"project:{acct}:{proj}",
    )
    assert resolve_scope_keys(scope=CacheScope.ACCOUNT, account_id=acct, project_id=proj) == (
        (f"account:{acct}",),
        f"account:{acct}",
    )
    assert resolve_scope_keys(
        scope=CacheScope.PROJECT_PRIVATE_WRITE, account_id=acct, project_id=proj
    ) == (
        (f"project:{acct}:{proj}", f"account:{acct}"),
        f"project:{acct}:{proj}",
    )


def test_search_hard_and_read_bypasses() -> None:
    acct, proj = uuid4(), uuid4()
    policy = EffectiveCachePolicy(cache_enabled=True, cache_semantic_enabled=True)

    # Disabled / TTL=0
    d_off = evaluate_search_policy(
        SearchRequest(query="python docs"),
        policy=policy.model_copy(update={"cache_enabled": False}),
        account_id=acct,
        project_id=proj,
    )
    assert not d_off.allow_read and not d_off.allow_write

    # Exa HIPAA
    d_hipaa = evaluate_search_policy(
        SearchRequest(
            query="patient chart",
            providerOptions=SearchProviderOptions(exa=ExaSearchOptions(compliance="hipaa")),
        ),
        policy=policy,
        account_id=acct,
        project_id=proj,
    )
    assert not d_hipaa.allow_read and not d_hipaa.allow_write
    assert d_hipaa.bypass_reason == "compliance:hipaa"

    # Firecrawl ZDR & store_in_cache=False
    d_zdr = evaluate_search_policy(
        SearchRequest(
            query="docs",
            providerOptions=SearchProviderOptions(
                firecrawl=FirecrawlSearchOptions(enterprise=("zdr",))
            ),
        ),
        policy=policy,
        account_id=acct,
        project_id=proj,
    )
    assert not d_zdr.allow_read and not d_zdr.allow_write

    d_nocache_fc = evaluate_search_policy(
        SearchRequest(
            query="docs",
            providerOptions=SearchProviderOptions(
                firecrawl=FirecrawlSearchOptions(
                    scrape_options=FirecrawlScrapeOptions(store_in_cache=False)
                )
            ),
        ),
        policy=policy,
        account_id=acct,
        project_id=proj,
    )
    assert not d_nocache_fc.allow_read and not d_nocache_fc.allow_write

    # PII in query
    d_pii = evaluate_search_policy(
        SearchRequest(query="user jane@example.com profile"),
        policy=policy,
        account_id=acct,
        project_id=proj,
    )
    assert not d_pii.allow_read and not d_pii.allow_write

    # Brave no_cache: bypass read, allow write-through refresh
    d_brave = evaluate_search_policy(
        SearchRequest(
            query="rust docs",
            providerOptions=SearchProviderOptions(brave=BraveSearchOptions(no_cache=True)),
        ),
        policy=policy,
        account_id=acct,
        project_id=proj,
    )
    assert not d_brave.allow_read and d_brave.allow_write

    # You.com source="fetch": bypass read
    d_you = evaluate_search_policy(
        SearchRequest(
            query="rust docs",
            providerOptions=SearchProviderOptions(
                you=YouSearchOptions(
                    extraction=YouExtractionOptions(mode="full_page", source="fetch")
                )
            ),
        ),
        policy=policy,
        account_id=acct,
        project_id=proj,
    )
    assert not d_you.allow_read and d_you.allow_write


def test_fetch_hard_and_read_bypasses_and_max_age() -> None:
    acct, proj = uuid4(), uuid4()
    policy = EffectiveCachePolicy(cache_enabled=True, fetch_cache_ttl_seconds=3600)

    # ZDR
    d_zdr = evaluate_fetch_policy(
        FetchRequest(url="https://example.com/a", zero_data_retention=True),
        policy=policy,
        account_id=acct,
        project_id=proj,
    )
    assert not d_zdr.allow_read and not d_zdr.allow_write

    # Exa HIPAA
    d_hipaa = evaluate_fetch_policy(
        FetchRequest(
            url="https://example.com/a",
            providerOptions=FetchProviderOptions(exa=ExaFetchOptions(compliance="hipaa")),
        ),
        policy=policy,
        account_id=acct,
        project_id=proj,
    )
    assert not d_hipaa.allow_read and not d_hipaa.allow_write

    # Stateful Firecrawl (headers / profile)
    d_stateful = evaluate_fetch_policy(
        FetchRequest(
            url="https://example.com/a",
            providerOptions=FetchProviderOptions(
                firecrawl=FirecrawlFetchOptions(profile=FirecrawlProfile(name="logged-in"))
            ),
        ),
        policy=policy,
        account_id=acct,
        project_id=proj,
    )
    assert not d_stateful.allow_read and not d_stateful.allow_write

    # Keenable live=True & Parallel disable_cache_fallback=True & ttl=0
    d_live = evaluate_fetch_policy(
        FetchRequest(
            url="https://example.com/a",
            providerOptions=FetchProviderOptions(keenable=KeenableFetchOptions(live=True)),
        ),
        policy=policy,
        account_id=acct,
        project_id=proj,
    )
    assert not d_live.allow_read and d_live.allow_write

    d_parallel = evaluate_fetch_policy(
        FetchRequest(
            url="https://example.com/a",
            providerOptions=FetchProviderOptions(
                parallel=ParallelFetchOptions(
                    advanced_settings=ParallelExtractSettings(
                        fetch_policy=ParallelFetchPolicy(disable_cache_fallback=True)
                    )
                )
            ),
        ),
        policy=policy,
        account_id=acct,
        project_id=proj,
    )
    assert not d_parallel.allow_read and d_parallel.allow_write

    d_ttl0 = evaluate_fetch_policy(
        FetchRequest(
            url="https://example.com/a",
            providerOptions=FetchProviderOptions(tinyfish=TinyfishFetchOptions(ttl=0)),
        ),
        policy=policy,
        account_id=acct,
        project_id=proj,
    )
    assert not d_ttl0.allow_read and d_ttl0.allow_write

    d_ims = evaluate_fetch_policy(
        FetchRequest(
            url="https://example.com/a",
            providerOptions=FetchProviderOptions(
                tinyfish=TinyfishFetchOptions(if_modified_since="Wed, 21 Oct 2026 07:28:00 GMT")
            ),
        ),
        policy=policy,
        account_id=acct,
        project_id=proj,
    )
    assert not d_ims.allow_read and d_ims.allow_write
    assert d_ims.bypass_reason == "caller:if_modified_since"


def test_volatility_classification_clamps_realtime_and_disables_semantic() -> None:
    acct, proj = uuid4(), uuid4()
    policy = EffectiveCachePolicy(
        cache_enabled=True, cache_semantic_enabled=True, cache_ttl_seconds=600
    )

    d_rt = evaluate_search_policy(
        SearchRequest(query="AAPL stock price today"),
        policy=policy,
        account_id=acct,
        project_id=proj,
    )
    assert d_rt.category is CacheVolatilityTier.REALTIME
    assert d_rt.effective_ttl_seconds <= 120
    assert d_rt.allow_semantic is False

    d_weather = evaluate_search_policy(
        SearchRequest(query="what is the weather"),
        policy=policy,
        account_id=acct,
        project_id=proj,
    )
    assert d_weather.category is CacheVolatilityTier.REALTIME
    assert d_weather.effective_ttl_seconds <= 120
    assert d_weather.allow_semantic is False

    now = datetime.now(UTC)
    c_dyn = classify_query_heuristic(
        "qdrant release notes",
        policy=policy,
        published_dates=(now - timedelta(hours=5), now - timedelta(hours=12)),
        now=now,
    )
    assert c_dyn.category is CacheVolatilityTier.DYNAMIC
    assert c_dyn.recommended_ttl_seconds <= policy.cache_ttl_seconds

    # Even if cache_ttl_dynamic_seconds > cache_ttl_seconds, DYNAMIC never exceeds SEMI_STATIC
    inverted_policy = EffectiveCachePolicy(cache_ttl_seconds=300, cache_ttl_dynamic_seconds=1800)
    c_dyn_clamped = classify_query_heuristic("latest pricing changes", policy=inverted_policy)
    assert c_dyn_clamped.category is CacheVolatilityTier.DYNAMIC
    assert c_dyn_clamped.recommended_ttl_seconds == 300

    c_ever = classify_query_heuristic("what is reciprocal rank fusion algorithm", policy=policy)
    assert c_ever.category is CacheVolatilityTier.EVERGREEN


@pytest.mark.parametrize(
    ("q1", "q2", "expected"),
    [
        ("python 3.12 release features", "python 3.13 release features", False),
        ("CVE-2026-1234 mitigation", "CVE-2026-9999 mitigation", False),
        ("disable sqlite wal mode", "enable sqlite wal mode", False),
        ("without redis caching", "with redis caching", False),
        ("site:docs.python.org asyncio", "site:realpython.com asyncio", False),
        ('"exact phrase" search', '"other phrase" search', False),
        ("HTTP 429 retry logic", "HTTP 503 retry logic", False),
        ("fix ECONNREFUSED on redis", "fix ETIMEDOUT on redis", False),
        ("fix ECONNREFUSED on redis", "fix econnrefused on redis", True),
        ("fix ECONNREFUSED on redis", "fix connection issue on redis", False),
        ("how does reciprocal rank fusion work", "explain reciprocal rank fusion", True),
        ("python 3.12 asyncio guide", "asyncio tutorial for python 3.12", True),
    ],
)
def test_stage2_lexical_and_entity_guard(q1: str, q2: str, expected: bool) -> None:
    assert passes_lexical_entity_guard(q1, q2) is expected


def test_tight_recency_filters_clamp_to_realtime_across_providers() -> None:
    policy = EffectiveCachePolicy(cache_enabled=True, cache_ttl_seconds=600)
    acct, proj = uuid4(), uuid4()
    tight_requests = [
        SearchRequest(
            query="python release",
            provider_options=SearchProviderOptions(brave=BraveSearchOptions(freshness="pd")),
        ),
        SearchRequest(
            query="python release",
            provider_options=SearchProviderOptions(exa=ExaSearchOptions(category="news")),
        ),
        SearchRequest(
            query="python release",
            provider_options=SearchProviderOptions(
                firecrawl=FirecrawlSearchOptions(sources=["news"])
            ),
        ),
        SearchRequest(
            query="python release",
            provider_options=SearchProviderOptions(
                tinyfish=TinyfishSearchOptions(recency_minutes=60)
            ),
        ),
        SearchRequest(
            query="python release",
            provider_options=SearchProviderOptions(tavily=TavilySearchParams(topic="news")),
        ),
        SearchRequest(
            query="python release",
            provider_options=SearchProviderOptions(you=YouSearchOptions(freshness="day")),
        ),
    ]
    for req in tight_requests:
        dec = evaluate_search_policy(req, policy=policy, account_id=acct, project_id=proj)
        assert dec.category is CacheVolatilityTier.REALTIME
        assert dec.effective_ttl_seconds == 120
        assert dec.allow_semantic is False


def test_quality_gate_slicing_and_per_item_provenance_stamping() -> None:
    now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    cached_at = now - timedelta(seconds=45)
    empty = SearchResponse(query="q", provider="exa", results=[])
    assert is_cacheable_search_response(empty) is False

    resp = SearchResponse(
        query="q",
        provider="exa",
        results=[
            SearchResult(title=f"R{i}", url=f"https://example.com/{i}", snippet="clean text")
            for i in range(5)
        ],
    )
    assert is_cacheable_search_response(resp) is True
    sliced = slice_search_response(resp, limit=2)
    assert len(sliced.results) == 2

    stamped = stamp_search_cache_info(
        sliced,
        cached=True,
        tier=CacheHitTier.SEMANTIC,
        now=now,
        cached_at=cached_at,
        ttl_seconds=300,
        category=CacheVolatilityTier.EVERGREEN,
        similarity=0.94,
        matched_query="original query",
        estimated_savings_usd=Decimal("0.005"),
    )
    assert stamped.cache is not None
    assert stamped.cache.cached is True
    assert stamped.cache.tier is CacheHitTier.SEMANTIC
    assert stamped.cache.age_seconds == 45
    assert stamped.cache.cached_item_count == 2
    assert stamped.cache.live_item_count == 0
    assert all(item.cache is not None and item.cache.cached is True for item in stamped.results)
    assert all(item.cache is not None and item.cache.age_seconds == 45 for item in stamped.results)

    doc_resp = FetchResponse(
        provider="exa",
        document=FetchedDocument(
            url="https://example.com/doc",
            content="A" * 500,
            title="Doc",
            fetched_at=cached_at,
        ),
    )
    assert is_cacheable_fetch_response(doc_resp) is True
    sliced_doc = slice_fetch_response(doc_resp, max_chars=100)
    assert len(sliced_doc.document.content) == 100
    assert sliced_doc.document.metadata["truncated"] is True
    stamped_doc = stamp_fetch_cache_info(
        sliced_doc,
        cached=True,
        tier=CacheHitTier.URL,
        now=now,
        cached_at=cached_at,
        ttl_seconds=3600,
        etag='"v1"',
    )
    assert stamped_doc.cache is not None
    assert stamped_doc.cache.etag == '"v1"'
    assert stamped_doc.cache.age_seconds == 45

    # Exact keys are deterministic
    k1 = exact_search_key(scope="account:1", normalized_query="hi", context_hash="ctx1")
    assert len(k1) == 64
    f_hash = fetch_extraction_profile_hash(
        FetchRequest(url="https://example.com"), provider_key="exa"
    )
    assert (
        len(
            document_fetch_key(
                scope="account:1",
                canonical_url="https://example.com/",
                extraction_profile_hash=f_hash,
            )
        )
        == 64
    )


def test_classify_query_heuristic_handles_naive_and_aware_published_dates() -> None:
    policy = EffectiveCachePolicy()
    now = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    naive_recent = (
        datetime(2026, 12, 9, 10, 0),
        datetime(2026, 12, 10, 8, 0),
    )
    res = classify_query_heuristic(
        "reciprocal rank fusion",
        policy=policy,
        published_dates=naive_recent,
        now=now,
    )
    assert res.category is CacheVolatilityTier.DYNAMIC

    naive_old = (datetime(2024, 1, 1, 0, 0), datetime(2024, 6, 1, 0, 0))
    res_old = classify_query_heuristic(
        "what is reciprocal rank fusion algorithm",
        policy=policy,
        published_dates=naive_old,
        now=now,
    )
    assert res_old.category is CacheVolatilityTier.EVERGREEN
