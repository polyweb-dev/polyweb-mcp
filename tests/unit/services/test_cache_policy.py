"""Unit tests for pure cache policy: normalization, keys, SEC-05 pruning, CacheMode, bypass."""

from __future__ import annotations

from copy import deepcopy
from enum import StrEnum
from typing import Any, cast
from uuid import uuid4

import pytest

from polyweb.models.cache import (
    CacheMode,
    CacheScope,
    CacheVolatilityTier,
    ClassificationResult,
    ClassifierBackendKind,
    EffectiveCachePolicy,
)
from polyweb.models.contracts import (
    FetchRequest,
    RoutingMode,
    RoutingPreference,
    SearchRequest,
)
from polyweb.models.provider_options import (
    BraveLocationHeaders,
    BraveSearchOptions,
    ExaContentsOptions,
    ExaFetchOptions,
    ExaSearchOptions,
    ExaTextOptions,
    FetchProviderOptions,
    FirecrawlAction,
    FirecrawlFetchOptions,
    FirecrawlProfile,
    FirecrawlRedactPII,
    FirecrawlScrapeOptions,
    FirecrawlSearchOptions,
    KeenableFetchOptions,
    ParallelExtractSettings,
    ParallelFetchOptions,
    ParallelFetchPolicy,
    ParallelFullContent,
    ParallelSearchOptions,
    ParallelSearchSettings,
    SearchProviderOptions,
    SerperSearchOptions,
    TinyfishFetchOptions,
    YouExtractionOptions,
    YouFetchOptions,
    YouSearchOptions,
)
from polyweb.services.cache_policy import (
    canonical_fetch_url,
    canonicalize_cache_url,
    document_fetch_key,
    embedding_fingerprint,
    evaluate_fetch_policy,
    evaluate_search_policy,
    exact_search_key,
    fetch_extraction_profile_hash,
    normalize_query,
    resolve_scope_keys,
    search_context_hash,
)


def test_normalize_query_collapses_case_nfkc_whitespace_and_trailing_question_marks() -> None:
    assert normalize_query("  What IS   Qdrant HNSW?? ") == "what is qdrant hnsw"
    assert (
        normalize_query("\uff31\uff44\uff52\uff41\uff4e\uff54\u3000\uff28\uff2e\uff33\uff37\uff1f")
        == "qdrant hnsw"
    )
    assert normalize_query('  site:docs.python.org "asyncio gather"  ') == (
        'site:docs.python.org "asyncio gather"'
    )
    assert normalize_query("?") == "?"
    assert normalize_query("  ???  ") == "???"
    assert normalize_query("   ") == ""


def test_embedding_fingerprint_isolates_model_dimensions_and_norm_version() -> None:
    fp1 = embedding_fingerprint(model_id=" jinaai/jina-embeddings-v2-small-en ", dimensions=512)
    fp2 = embedding_fingerprint(model_id="jinaai/jina-embeddings-v2-small-en", dimensions=512)
    fp3 = embedding_fingerprint(model_id="jinaai/jina-embeddings-v2-small-en", dimensions=384)
    fp4 = embedding_fingerprint(model_id="Snowflake/snowflake-arctic-embed-xs", dimensions=384)
    fp5 = embedding_fingerprint(
        model_id="jinaai/jina-embeddings-v2-small-en",
        dimensions=512,
        normalization_version="v2",
    )
    assert fp1 == fp2
    assert fp1 is not None and len(fp1) == 16
    assert len({fp1, fp3, fp4, fp5}) == 4
    assert embedding_fingerprint(model_id=None, dimensions=512) is None
    assert embedding_fingerprint(model_id="", dimensions=512) is None
    assert embedding_fingerprint(model_id="   ", dimensions=512) is None


def test_canonicalize_cache_url_normalizes_valid_and_survives_malformed_ipv6() -> None:
    assert (
        canonicalize_cache_url(
            "HTTP://WWW.Example.COM:80/docs/?utm_source=x&fbclid=1&b=2&a=1#section"
        )
        == "https://example.com/docs?a=1&b=2"
    )
    assert (
        canonicalize_cache_url("https://[2001:db8::1]:443/api/?ref=nav")
        == "https://[2001:db8::1]/api"
    )
    assert canonicalize_cache_url("   ") == ""

    req = FetchRequest(url="http://www.example.com/guide/?utm_medium=email&k=v#top")
    assert canonical_fetch_url(req) == "https://example.com/guide?k=v"

    # Malformed IPv6 URLs cause urllib.parse.urlsplit() to raise ValueError; never crash.
    for malformed in ("https://[::1/path", "https://[bad:ipv6/doc", "https://example.com]/a"):
        assert canonicalize_cache_url(f"  {malformed}  ") == malformed
        constructed = FetchRequest.model_construct(url=malformed)  # type: ignore[arg-type]
        assert canonical_fetch_url(constructed) == malformed


def test_resolve_scope_keys_enforces_tenant_and_project_isolation() -> None:
    acct_a, acct_b = uuid4(), uuid4()
    proj_1, proj_2 = uuid4(), uuid4()

    assert resolve_scope_keys(scope=CacheScope.PROJECT, account_id=acct_a, project_id=proj_1) == (
        (f"project:{acct_a}:{proj_1}",),
        f"project:{acct_a}:{proj_1}",
    )
    assert resolve_scope_keys(scope=CacheScope.ACCOUNT, account_id=acct_a, project_id=proj_1) == (
        (f"account:{acct_a}",),
        f"account:{acct_a}",
    )
    assert resolve_scope_keys(
        scope=CacheScope.PROJECT_PRIVATE_WRITE, account_id=acct_a, project_id=proj_1
    ) == (
        (f"project:{acct_a}:{proj_1}", f"account:{acct_a}"),
        f"project:{acct_a}:{proj_1}",
    )

    # Cross-tenant isolation: different accounts never share any read or write scope
    read_a, write_a = resolve_scope_keys(
        scope=CacheScope.ACCOUNT, account_id=acct_a, project_id=proj_1
    )
    read_b, write_b = resolve_scope_keys(
        scope=CacheScope.ACCOUNT, account_id=acct_b, project_id=proj_1
    )
    assert set(read_a).isdisjoint(read_b)
    assert write_a != write_b

    # Same-account different projects isolate PROJECT writes but share ACCOUNT reads
    p1_read, p1_write = resolve_scope_keys(
        scope=CacheScope.PROJECT_PRIVATE_WRITE, account_id=acct_a, project_id=proj_1
    )
    p2_read, p2_write = resolve_scope_keys(
        scope=CacheScope.PROJECT_PRIVATE_WRITE, account_id=acct_a, project_id=proj_2
    )
    assert p1_write != p2_write
    assert p1_read[1] == p2_read[1] == f"account:{acct_a}"


def test_resolve_scope_keys_normalizes_strings_and_rejects_invalid_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    acct, proj = uuid4(), uuid4()

    # Raw StrEnum values must normalize to their exact scope, NEVER widen to ACCOUNT.
    assert resolve_scope_keys(scope=cast(Any, "project"), account_id=acct, project_id=proj) == (
        (f"project:{acct}:{proj}",),
        f"project:{acct}:{proj}",
    )
    assert resolve_scope_keys(
        scope=cast(Any, "project_private_write"), account_id=acct, project_id=proj
    ) == (
        (f"project:{acct}:{proj}", f"account:{acct}"),
        f"project:{acct}:{proj}",
    )
    assert resolve_scope_keys(scope=cast(Any, "account"), account_id=acct, project_id=proj) == (
        (f"account:{acct}",),
        f"account:{acct}",
    )

    # Unknown / invalid scopes must fail closed with ValueError (never default to ACCOUNT).
    for bad_scope in ("global", "typo", "", None, 123):
        with pytest.raises(ValueError):
            resolve_scope_keys(scope=cast(Any, bad_scope), account_id=acct, project_id=proj)

    # Non-UUID account_id / project_id (including delimiter-injection strings) must raise TypeError.
    for bad_acct, bad_proj in (
        ("a:b", "c"),
        ("a", "b:c"),
        (str(acct), proj),
        (acct, str(proj)),
        (None, proj),
        (acct, 123),
    ):
        with pytest.raises(TypeError, match="UUID"):
            resolve_scope_keys(
                scope=CacheScope.PROJECT,
                account_id=cast(Any, bad_acct),
                project_id=cast(Any, bad_proj),
            )

    # Future unexpected CacheScope enum member must fail closed with ValueError.
    class _ExtendedCacheScope(StrEnum):
        PROJECT = "project"
        PROJECT_PRIVATE_WRITE = "project_private_write"
        ACCOUNT = "account"
        ORG = "org"

    monkeypatch.setattr("polyweb.services.cache_policy.CacheScope", _ExtendedCacheScope)
    with pytest.raises(ValueError, match="unsupported cache scope"):
        resolve_scope_keys(
            scope=cast(Any, _ExtendedCacheScope.ORG), account_id=acct, project_id=proj
        )


def test_search_context_hash_and_exact_key_invariance_and_isolation() -> None:
    req_5 = SearchRequest(
        query="qdrant",
        limit=5,
        domains=(" B.com ", "a.com"),
        language="EN",
        country_code="us",
        cache_mode=CacheMode.AUTO,
    )
    req_10 = SearchRequest(
        query="qdrant",
        limit=10,
        domains=("a.com", "b.com", "A.COM"),
        language="en",
        country_code="US",
        cache_mode=CacheMode.CACHED,
    )
    req_live = req_5.model_copy(update={"cache_mode": CacheMode.LIVE})
    assert (
        search_context_hash(req_5, provider_key="exa")
        == search_context_hash(req_10, provider_key="exa")
        == search_context_hash(req_live, provider_key="exa")
    )
    assert search_context_hash(req_5, provider_key="exa") != search_context_hash(
        req_5, provider_key="tavily"
    )

    b1, b2 = uuid4(), uuid4()
    assert search_context_hash(
        SearchRequest(query="qdrant", extra_bundles=0), provider_key="exa"
    ) != search_context_hash(SearchRequest(query="qdrant", extra_bundles=2), provider_key="exa")
    assert search_context_hash(
        SearchRequest(query="qdrant", mode="fast"), provider_key="exa"
    ) != search_context_hash(SearchRequest(query="qdrant", mode="advanced"), provider_key="exa")
    assert search_context_hash(
        SearchRequest(query="qdrant", routing=RoutingPreference(binding_id=b1)), provider_key="exa"
    ) != search_context_hash(
        SearchRequest(query="qdrant", routing=RoutingPreference(binding_id=b2)), provider_key="exa"
    )

    # fanout=True and routing.mode=FANOUT canonicalize identically
    req_fanout_flag = SearchRequest(query="qdrant", fanout=True)
    req_fanout_mode = SearchRequest(
        query="qdrant", routing=RoutingPreference(mode=RoutingMode.FANOUT)
    )
    assert search_context_hash(req_fanout_flag, provider_key="fanout") == search_context_hash(
        req_fanout_mode, provider_key="fanout"
    )
    assert search_context_hash(req_fanout_flag, provider_key="fanout") != search_context_hash(
        SearchRequest(query="qdrant"), provider_key="fanout"
    )

    # Bypass-only search options strip cleanly to match provider_options=None
    req_none = SearchRequest(query="qdrant")
    bypass_only_requests = [
        SearchRequest(
            query="qdrant",
            provider_options=SearchProviderOptions(brave=BraveSearchOptions(no_cache=True)),
        ),
        SearchRequest(
            query="qdrant",
            provider_options=SearchProviderOptions(
                exa=ExaSearchOptions(contents=ExaContentsOptions(max_age_hours=0))
            ),
        ),
        SearchRequest(
            query="qdrant",
            provider_options=SearchProviderOptions(
                firecrawl=FirecrawlSearchOptions(
                    scrape_options=FirecrawlScrapeOptions(max_age=0, min_age=30)
                )
            ),
        ),
        SearchRequest(
            query="qdrant",
            provider_options=SearchProviderOptions(
                parallel=ParallelSearchOptions(
                    advanced_settings=ParallelSearchSettings(
                        fetch_policy=ParallelFetchPolicy(
                            max_age_seconds=600, disable_cache_fallback=True
                        )
                    )
                )
            ),
        ),
    ]
    for req in bypass_only_requests:
        assert search_context_hash(req_none, provider_key="exa") == search_context_hash(
            req, provider_key="exa"
        )

    # Exact keys are 64-hex SHA-256 and isolate scope, query, and context_hash
    ctx = search_context_hash(req_none, provider_key="exa")
    k1 = exact_search_key(scope="account:a", normalized_query="qdrant", context_hash=ctx)
    k2 = exact_search_key(scope="account:b", normalized_query="qdrant", context_hash=ctx)
    k3 = exact_search_key(scope="account:a", normalized_query="redis", context_hash=ctx)
    assert len(k1) == 64 and len({k1, k2, k3}) == 3


def test_fetch_extraction_profile_hash_and_document_key_invariance_and_stripping() -> None:
    b1, b2 = uuid4(), uuid4()
    f_none = FetchRequest(url="https://example.com", max_chars=500, cache_mode=CacheMode.AUTO)
    f_more = FetchRequest(url="https://example.com", max_chars=2000, cache_mode=CacheMode.CACHED)
    assert fetch_extraction_profile_hash(
        f_none, provider_key="firecrawl"
    ) == fetch_extraction_profile_hash(f_more, provider_key="firecrawl")

    # Shape & routing parameters isolate extraction profile
    assert fetch_extraction_profile_hash(
        FetchRequest(url="https://example.com", routing=RoutingPreference(binding_id=b1)),
        provider_key="exa",
    ) != fetch_extraction_profile_hash(
        FetchRequest(url="https://example.com", routing=RoutingPreference(binding_id=b2)),
        provider_key="exa",
    )
    assert fetch_extraction_profile_hash(
        f_none, provider_key="exa"
    ) != fetch_extraction_profile_hash(
        FetchRequest(url="https://example.com", json_extract=True), provider_key="exa"
    )
    assert fetch_extraction_profile_hash(
        f_none, provider_key="exa"
    ) != fetch_extraction_profile_hash(
        FetchRequest(url="https://example.com", enhanced=True), provider_key="exa"
    )
    assert fetch_extraction_profile_hash(
        f_none, provider_key="exa"
    ) != fetch_extraction_profile_hash(
        FetchRequest(url="https://example.com", pdf_pages=3), provider_key="exa"
    )

    # All freshness / bypass-only fetch options collapse cleanly to match provider_options=None
    bypass_only_fetches = [
        FetchRequest(
            url="https://example.com",
            provider_options=FetchProviderOptions(
                firecrawl=FirecrawlFetchOptions(max_age=0, min_age=10)
            ),
        ),
        FetchRequest(
            url="https://example.com",
            provider_options=FetchProviderOptions(you=YouFetchOptions(max_age=60)),
        ),
        FetchRequest(
            url="https://example.com",
            provider_options=FetchProviderOptions(
                tinyfish=TinyfishFetchOptions(
                    ttl=0,
                    if_none_match='"v1"',
                    if_modified_since="Wed, 21 Oct 2026 07:28:00 GMT",
                )
            ),
        ),
        FetchRequest(
            url="https://example.com",
            provider_options=FetchProviderOptions(exa=ExaFetchOptions(max_age_hours=0)),
        ),
        FetchRequest(
            url="https://example.com",
            provider_options=FetchProviderOptions(keenable=KeenableFetchOptions(live=True)),
        ),
        FetchRequest(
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
        ),
    ]
    base_hash = fetch_extraction_profile_hash(f_none, provider_key="firecrawl")
    for req in bypass_only_fetches:
        assert fetch_extraction_profile_hash(req, provider_key="firecrawl") == base_hash

    d1 = document_fetch_key(
        scope="account:a", canonical_url="https://example.com/", extraction_profile_hash=base_hash
    )
    d2 = document_fetch_key(
        scope="account:b", canonical_url="https://example.com/", extraction_profile_hash=base_hash
    )
    assert len(d1) == 64 and d1 != d2


def test_sec05_reg06_selective_pruning_preserves_caller_empty_dicts_and_lists() -> None:
    """SEC-05 / REG-06: caller-supplied `{}` leaves like `firecrawl.redact_pii={}` never collide."""

    # Fetch matrix: Firecrawl redact_pii={} vs {} vs {"firecrawl": {}} vs bools vs bypass-only
    f_none = FetchRequest(url="https://example.com")
    f_fc_empty = FetchRequest(
        url="https://example.com",
        provider_options=FetchProviderOptions(firecrawl=FirecrawlFetchOptions()),
    )
    f_redact_empty = FetchRequest(
        url="https://example.com",
        provider_options=FetchProviderOptions(
            firecrawl=FirecrawlFetchOptions(redact_pii=FirecrawlRedactPII())
        ),
    )
    f_redact_true = FetchRequest(
        url="https://example.com",
        provider_options=FetchProviderOptions(firecrawl=FirecrawlFetchOptions(redact_pii=True)),
    )
    f_redact_false = FetchRequest(
        url="https://example.com",
        provider_options=FetchProviderOptions(firecrawl=FirecrawlFetchOptions(redact_pii=False)),
    )
    f_max_age_only = FetchRequest(
        url="https://example.com",
        provider_options=FetchProviderOptions(firecrawl=FirecrawlFetchOptions(max_age=0)),
    )
    f_mixed_redact_and_max_age = FetchRequest(
        url="https://example.com",
        provider_options=FetchProviderOptions(
            firecrawl=FirecrawlFetchOptions(redact_pii=FirecrawlRedactPII(), max_age=0)
        ),
    )
    f_empty_list = FetchRequest(
        url="https://example.com",
        provider_options=FetchProviderOptions(firecrawl=FirecrawlFetchOptions(include_tags=())),
    )
    f_empty_list_and_max_age = FetchRequest(
        url="https://example.com",
        provider_options=FetchProviderOptions(
            firecrawl=FirecrawlFetchOptions(include_tags=(), max_age=0)
        ),
    )

    hashes = {
        "none": fetch_extraction_profile_hash(f_none, provider_key="firecrawl"),
        "fc_empty": fetch_extraction_profile_hash(f_fc_empty, provider_key="firecrawl"),
        "redact_empty": fetch_extraction_profile_hash(f_redact_empty, provider_key="firecrawl"),
        "redact_true": fetch_extraction_profile_hash(f_redact_true, provider_key="firecrawl"),
        "redact_false": fetch_extraction_profile_hash(f_redact_false, provider_key="firecrawl"),
        "empty_list": fetch_extraction_profile_hash(f_empty_list, provider_key="firecrawl"),
    }
    assert len(set(hashes.values())) == len(hashes)
    assert fetch_extraction_profile_hash(f_max_age_only, provider_key="firecrawl") == hashes["none"]
    assert (
        fetch_extraction_profile_hash(f_mixed_redact_and_max_age, provider_key="firecrawl")
        == hashes["redact_empty"]
    )
    assert (
        fetch_extraction_profile_hash(f_empty_list_and_max_age, provider_key="firecrawl")
        == hashes["empty_list"]
    )

    # Nested Parallel mixed case: strip bypass fetch_policy while keeping full_content={}
    f_par_full_only = FetchRequest(
        url="https://example.com",
        provider_options=FetchProviderOptions(
            parallel=ParallelFetchOptions(
                advanced_settings=ParallelExtractSettings(full_content=ParallelFullContent())
            )
        ),
    )
    f_par_mixed = FetchRequest(
        url="https://example.com",
        provider_options=FetchProviderOptions(
            parallel=ParallelFetchOptions(
                advanced_settings=ParallelExtractSettings(
                    fetch_policy=ParallelFetchPolicy(max_age_seconds=600),
                    full_content=ParallelFullContent(),
                )
            )
        ),
    )
    f_par_empty_fp = FetchRequest(
        url="https://example.com",
        provider_options=FetchProviderOptions(
            parallel=ParallelFetchOptions(
                advanced_settings=ParallelExtractSettings(fetch_policy=ParallelFetchPolicy())
            )
        ),
    )
    h_par_none = fetch_extraction_profile_hash(f_none, provider_key="parallel")
    h_par_full = fetch_extraction_profile_hash(f_par_full_only, provider_key="parallel")
    h_par_mixed = fetch_extraction_profile_hash(f_par_mixed, provider_key="parallel")
    h_par_empty_fp = fetch_extraction_profile_hash(f_par_empty_fp, provider_key="parallel")
    assert h_par_full == h_par_mixed
    assert len({h_par_none, h_par_full, h_par_empty_fp}) == 3

    # Exa fetch empty leaf `text={}` preserved across bypass stripping
    f_exa_text = FetchRequest(
        url="https://example.com",
        provider_options=FetchProviderOptions(exa=ExaFetchOptions(text=ExaTextOptions())),
    )
    f_exa_text_mixed = FetchRequest(
        url="https://example.com",
        provider_options=FetchProviderOptions(
            exa=ExaFetchOptions(text=ExaTextOptions(), max_age_hours=0)
        ),
    )
    h_exa_none = fetch_extraction_profile_hash(f_none, provider_key="exa")
    h_exa_text = fetch_extraction_profile_hash(f_exa_text, provider_key="exa")
    assert h_exa_text != h_exa_none
    assert fetch_extraction_profile_hash(f_exa_text_mixed, provider_key="exa") == h_exa_text

    # Search matrix: Firecrawl scrape_options.redact_pii={}, Exa contents.text={}, Brave location={}
    s_none = SearchRequest(query="docs")
    s_fc_empty = SearchRequest(
        query="docs", provider_options=SearchProviderOptions(firecrawl=FirecrawlSearchOptions())
    )
    s_fc_scrape_empty = SearchRequest(
        query="docs",
        provider_options=SearchProviderOptions(
            firecrawl=FirecrawlSearchOptions(scrape_options=FirecrawlScrapeOptions())
        ),
    )
    s_fc_redact = SearchRequest(
        query="docs",
        provider_options=SearchProviderOptions(
            firecrawl=FirecrawlSearchOptions(
                scrape_options=FirecrawlScrapeOptions(redact_pii=FirecrawlRedactPII())
            )
        ),
    )
    s_fc_redact_mixed = SearchRequest(
        query="docs",
        provider_options=SearchProviderOptions(
            firecrawl=FirecrawlSearchOptions(
                scrape_options=FirecrawlScrapeOptions(redact_pii=FirecrawlRedactPII(), max_age=0)
            )
        ),
    )
    s_hashes = {
        "none": search_context_hash(s_none, provider_key="firecrawl"),
        "fc_empty": search_context_hash(s_fc_empty, provider_key="firecrawl"),
        "scrape_empty": search_context_hash(s_fc_scrape_empty, provider_key="firecrawl"),
        "redact_empty": search_context_hash(s_fc_redact, provider_key="firecrawl"),
    }
    assert len(set(s_hashes.values())) == len(s_hashes)
    assert (
        search_context_hash(s_fc_redact_mixed, provider_key="firecrawl") == s_hashes["redact_empty"]
    )

    s_brave_loc = SearchRequest(
        query="docs",
        provider_options=SearchProviderOptions(
            brave=BraveSearchOptions(location=BraveLocationHeaders())
        ),
    )
    s_brave_loc_mixed = SearchRequest(
        query="docs",
        provider_options=SearchProviderOptions(
            brave=BraveSearchOptions(location=BraveLocationHeaders(), no_cache=True)
        ),
    )
    h_brave_loc = search_context_hash(s_brave_loc, provider_key="brave")
    assert h_brave_loc != search_context_hash(s_none, provider_key="brave")
    assert search_context_hash(s_brave_loc_mixed, provider_key="brave") == h_brave_loc


def test_evaluate_search_policy_auto_mode_hard_and_read_bypasses() -> None:
    acct, proj = uuid4(), uuid4()
    policy = EffectiveCachePolicy(
        cache_enabled=True,
        cache_semantic_enabled=True,
        cache_ttl_seconds=300,
        cache_scope=CacheScope.PROJECT_PRIVATE_WRITE,
    )

    # Normal cache-eligible request
    d_ok = evaluate_search_policy(
        SearchRequest(query="python asyncio guide"),
        policy=policy,
        account_id=acct,
        project_id=proj,
    )
    assert d_ok.allow_read is True
    assert d_ok.allow_write is True
    assert d_ok.allow_upstream is True
    assert d_ok.cache_mode is CacheMode.AUTO
    assert d_ok.bypass_reason is None
    assert d_ok.effective_ttl_seconds == 300
    assert d_ok.allow_semantic is True
    assert d_ok.category is CacheVolatilityTier.SEMI_STATIC
    assert d_ok.read_scopes == (f"project:{acct}:{proj}", f"account:{acct}")
    assert d_ok.write_scope == f"project:{acct}:{proj}"
    assert d_ok.caller_max_age_seconds is None

    d_no_sem = evaluate_search_policy(
        SearchRequest(query="python asyncio guide"),
        policy=policy.model_copy(update={"cache_semantic_enabled": False}),
        account_id=acct,
        project_id=proj,
    )
    assert d_no_sem.allow_read is True and d_no_sem.allow_write is True
    assert d_no_sem.allow_semantic is False

    # Optional ClassificationResult hooks volatility tier, TTL, semantic flag, and cacheability
    rt_cls = ClassificationResult(
        category=CacheVolatilityTier.REALTIME,
        sub_category="live",
        recommended_ttl_seconds=90,
        confidence=0.9,
        source=ClassifierBackendKind.HEURISTIC,
        reason="realtime",
        cacheable=True,
    )
    d_rt = evaluate_search_policy(
        SearchRequest(query="aapl price"),
        policy=policy,
        account_id=acct,
        project_id=proj,
        classification=rt_cls,
    )
    assert d_rt.allow_read is True and d_rt.allow_write is True
    assert d_rt.allow_semantic is False
    assert d_rt.effective_ttl_seconds == 90
    assert d_rt.category is CacheVolatilityTier.REALTIME

    uncacheable_cls = rt_cls.model_copy(update={"recommended_ttl_seconds": 0, "cacheable": False})
    d_no_write = evaluate_search_policy(
        SearchRequest(query="aapl price"),
        policy=policy,
        account_id=acct,
        project_id=proj,
        classification=uncacheable_cls,
    )
    assert d_no_write.allow_read is True
    assert d_no_write.allow_write is False
    assert d_no_write.allow_upstream is True
    assert d_no_write.write_scope == ""

    d_no_read_no_write = evaluate_search_policy(
        SearchRequest(
            query="aapl price",
            provider_options=SearchProviderOptions(brave=BraveSearchOptions(no_cache=True)),
        ),
        policy=policy,
        account_id=acct,
        project_id=proj,
        classification=uncacheable_cls,
    )
    assert d_no_read_no_write.allow_read is False
    assert d_no_read_no_write.allow_write is False
    assert d_no_read_no_write.allow_upstream is True
    assert d_no_read_no_write.bypass_reason == "caller:no_cache"
    assert d_no_read_no_write.read_scopes == ()

    # Hard bypasses (allow_read=False, allow_write=False, allow_upstream=True)
    hard_cases = [
        (
            SearchRequest(query="python docs"),
            policy.model_copy(update={"cache_enabled": False}),
            "cache_disabled",
        ),
        (
            SearchRequest(query="python docs"),
            policy.model_copy(update={"cache_ttl_seconds": 0}),
            "ttl_zero",
        ),
        (SearchRequest(query="user jane@example.com profile"), policy, "pii:email"),
        (SearchRequest(query="fetch http://10.0.0.5/status"), policy, "sensitive:private_host"),
        (
            SearchRequest(
                query="patient chart",
                provider_options=SearchProviderOptions(exa=ExaSearchOptions(compliance="hipaa")),
            ),
            policy,
            "compliance:hipaa",
        ),
        (
            SearchRequest(
                query="patient chart",
                provider_options=SearchProviderOptions(
                    exa=ExaSearchOptions(contents=ExaContentsOptions(compliance="hipaa"))
                ),
            ),
            policy,
            "compliance:hipaa",
        ),
        (
            SearchRequest(
                query="docs",
                provider_options=SearchProviderOptions(
                    firecrawl=FirecrawlSearchOptions(enterprise=("zdr",))
                ),
            ),
            policy,
            "compliance:zdr",
        ),
        (
            SearchRequest(
                query="docs",
                provider_options=SearchProviderOptions(
                    firecrawl=FirecrawlSearchOptions(
                        scrape_options=FirecrawlScrapeOptions(zero_data_retention=True)
                    )
                ),
            ),
            policy,
            "compliance:zdr",
        ),
        (
            SearchRequest(
                query="docs",
                provider_options=SearchProviderOptions(
                    firecrawl=FirecrawlSearchOptions(
                        scrape_options=FirecrawlScrapeOptions(store_in_cache=False)
                    )
                ),
            ),
            policy,
            "provider_opt:store_in_cache_false",
        ),
        (
            SearchRequest(
                query="docs",
                provider_options=SearchProviderOptions(
                    firecrawl=FirecrawlSearchOptions(
                        scrape_options=FirecrawlScrapeOptions(headers={"Cookie": "sid=1"})
                    )
                ),
            ),
            policy,
            "stateful_fetch",
        ),
        (
            SearchRequest(
                query="docs",
                provider_options=SearchProviderOptions(
                    firecrawl=FirecrawlSearchOptions(
                        scrape_options=FirecrawlScrapeOptions(
                            actions=(FirecrawlAction(type="click", selector="#go"),)
                        )
                    )
                ),
            ),
            policy,
            "stateful_fetch",
        ),
        (
            SearchRequest(
                query="docs",
                provider_options=SearchProviderOptions(
                    firecrawl=FirecrawlSearchOptions(
                        scrape_options=FirecrawlScrapeOptions(
                            profile=FirecrawlProfile(name="logged-in")
                        )
                    )
                ),
            ),
            policy,
            "stateful_fetch",
        ),
        (
            SearchRequest(
                query="rust docs",
                provider_options=SearchProviderOptions(
                    you=YouSearchOptions(
                        extraction=YouExtractionOptions(mode="full_page", source="fetch")
                    )
                ),
            ),
            policy,
            "caller:you_live_fetch",
        ),
    ]
    for req, pol, expected_reason in hard_cases:
        dec = evaluate_search_policy(req, policy=pol, account_id=acct, project_id=proj)
        assert dec.allow_read is False
        assert dec.allow_write is False
        assert dec.allow_upstream is True
        assert dec.cache_mode is CacheMode.AUTO
        assert dec.bypass_reason == expected_reason
        assert dec.read_scopes == ()
        assert dec.write_scope == ""

    # Benign Firecrawl options (with and without scrape_options) & You.com blend do NOT bypass
    d_benign_fc_only = evaluate_search_policy(
        SearchRequest(
            query="rust docs",
            provider_options=SearchProviderOptions(
                firecrawl=FirecrawlSearchOptions(enterprise=("anon",))
            ),
        ),
        policy=policy,
        account_id=acct,
        project_id=proj,
    )
    assert d_benign_fc_only.allow_read is True and d_benign_fc_only.allow_write is True

    d_benign = evaluate_search_policy(
        SearchRequest(
            query="rust docs",
            provider_options=SearchProviderOptions(
                firecrawl=FirecrawlSearchOptions(
                    scrape_options=FirecrawlScrapeOptions(only_main_content=True)
                ),
                you=YouSearchOptions(
                    extraction=YouExtractionOptions(mode="full_page", source="blend")
                ),
                exa=ExaSearchOptions(contents=ExaContentsOptions(max_age_hours=-1)),
            ),
        ),
        policy=policy,
        account_id=acct,
        project_id=proj,
    )
    assert d_benign.allow_read is True and d_benign.allow_write is True
    assert d_benign.caller_max_age_seconds is None

    # Read bypasses in AUTO mode (allow_read=False, allow_write=True, allow_upstream=True)
    read_bypass_cases = [
        (
            SearchRequest(
                query="rust docs",
                provider_options=SearchProviderOptions(brave=BraveSearchOptions(no_cache=True)),
            ),
            "caller:no_cache",
            None,
        ),
        (
            SearchRequest(
                query="rust docs",
                provider_options=SearchProviderOptions(
                    parallel=ParallelSearchOptions(
                        advanced_settings=ParallelSearchSettings(
                            fetch_policy=ParallelFetchPolicy(disable_cache_fallback=True)
                        )
                    )
                ),
            ),
            "caller:disable_cache_fallback",
            None,
        ),
        (
            SearchRequest(
                query="rust docs",
                provider_options=SearchProviderOptions(
                    exa=ExaSearchOptions(contents=ExaContentsOptions(max_age_hours=0))
                ),
            ),
            "caller:max_age_zero",
            0,
        ),
        (
            SearchRequest(
                query="rust docs",
                provider_options=SearchProviderOptions(
                    firecrawl=FirecrawlSearchOptions(
                        scrape_options=FirecrawlScrapeOptions(max_age=0)
                    )
                ),
            ),
            "caller:max_age_zero",
            0,
        ),
    ]
    for req, expected_reason, expected_age in read_bypass_cases:
        dec = evaluate_search_policy(req, policy=policy, account_id=acct, project_id=proj)
        assert dec.allow_read is False
        assert dec.allow_write is True
        assert dec.allow_upstream is True
        assert dec.allow_semantic is False
        assert dec.bypass_reason == expected_reason
        assert dec.read_scopes == ()
        assert dec.write_scope == f"project:{acct}:{proj}"
        assert dec.caller_max_age_seconds == expected_age

    # Positive caller_max_age_seconds chooses the tightest constraint across providers
    d_age = evaluate_search_policy(
        SearchRequest(
            query="rust docs",
            provider_options=SearchProviderOptions(
                exa=ExaSearchOptions(contents=ExaContentsOptions(max_age_hours=2)),
                firecrawl=FirecrawlSearchOptions(
                    scrape_options=FirecrawlScrapeOptions(max_age=180_000)
                ),
                parallel=ParallelSearchOptions(
                    advanced_settings=ParallelSearchSettings(
                        fetch_policy=ParallelFetchPolicy(max_age_seconds=600)
                    )
                ),
            ),
        ),
        policy=policy,
        account_id=acct,
        project_id=proj,
    )
    assert d_age.allow_read is True and d_age.allow_write is True
    assert d_age.caller_max_age_seconds == 180


def test_evaluate_search_policy_live_and_cached_modes() -> None:
    acct, proj = uuid4(), uuid4()
    policy = EffectiveCachePolicy(
        cache_enabled=True, cache_semantic_enabled=True, cache_ttl_seconds=300
    )

    # CacheMode.LIVE always bypasses cache completely and allows upstream
    for req, pol in (
        (SearchRequest(query="python docs", cache_mode=CacheMode.LIVE), policy),
        (
            SearchRequest(query="python docs", cache_mode=CacheMode.LIVE),
            policy.model_copy(update={"cache_enabled": False}),
        ),
        (SearchRequest(query="jane@example.com", cache_mode=CacheMode.LIVE), policy),
    ):
        d_live = evaluate_search_policy(req, policy=pol, account_id=acct, project_id=proj)
        assert d_live.allow_read is False
        assert d_live.allow_write is False
        assert d_live.allow_upstream is True
        assert d_live.cache_mode is CacheMode.LIVE
        assert d_live.bypass_reason == "cache_mode_live"
        assert d_live.allow_semantic is False
        assert d_live.read_scopes == ()
        assert d_live.write_scope == ""

    # CacheMode.CACHED on eligible request: read-only, never writes, never calls upstream
    d_cached = evaluate_search_policy(
        SearchRequest(
            query="python docs",
            cache_mode=CacheMode.CACHED,
            provider_options=SearchProviderOptions(
                parallel=ParallelSearchOptions(
                    advanced_settings=ParallelSearchSettings(
                        fetch_policy=ParallelFetchPolicy(max_age_seconds=600)
                    )
                )
            ),
        ),
        policy=policy,
        account_id=acct,
        project_id=proj,
    )
    assert d_cached.allow_read is True
    assert d_cached.allow_write is False
    assert d_cached.allow_upstream is False
    assert d_cached.cache_mode is CacheMode.CACHED
    assert d_cached.bypass_reason is None
    assert d_cached.allow_semantic is True
    assert d_cached.read_scopes == (f"account:{acct}",)
    assert d_cached.write_scope == ""
    assert d_cached.caller_max_age_seconds == 600

    # CacheMode.CACHED with disabled cache, TTL=0, sensitive/PII, compliance, or contradictory opts
    blocked_cached_cases = [
        (
            SearchRequest(query="python docs", cache_mode=CacheMode.CACHED),
            policy.model_copy(update={"cache_enabled": False}),
            "cache_disabled",
        ),
        (
            SearchRequest(query="python docs", cache_mode=CacheMode.CACHED),
            policy.model_copy(update={"cache_ttl_seconds": 0}),
            "ttl_zero",
        ),
        (
            SearchRequest(query="email jane@example.com", cache_mode=CacheMode.CACHED),
            policy,
            "pii:email",
        ),
        (
            SearchRequest(query="http://127.0.0.1:8080/admin", cache_mode=CacheMode.CACHED),
            policy,
            "sensitive:private_host",
        ),
        (
            SearchRequest(
                query="docs",
                cache_mode=CacheMode.CACHED,
                provider_options=SearchProviderOptions(exa=ExaSearchOptions(compliance="hipaa")),
            ),
            policy,
            "compliance:hipaa",
        ),
        (
            SearchRequest(
                query="docs",
                cache_mode=CacheMode.CACHED,
                provider_options=SearchProviderOptions(brave=BraveSearchOptions(no_cache=True)),
            ),
            policy,
            "caller:no_cache",
        ),
        (
            SearchRequest(
                query="docs",
                cache_mode=CacheMode.CACHED,
                provider_options=SearchProviderOptions(
                    exa=ExaSearchOptions(contents=ExaContentsOptions(max_age_hours=0))
                ),
            ),
            policy,
            "caller:max_age_zero",
        ),
        (
            SearchRequest(
                query="docs",
                cache_mode=CacheMode.CACHED,
                provider_options=SearchProviderOptions(
                    you=YouSearchOptions(
                        extraction=YouExtractionOptions(mode="full_page", source="fetch")
                    )
                ),
            ),
            policy,
            "caller:you_live_fetch",
        ),
        (
            SearchRequest(
                query="docs",
                cache_mode=CacheMode.CACHED,
                provider_options=SearchProviderOptions(
                    parallel=ParallelSearchOptions(
                        advanced_settings=ParallelSearchSettings(
                            fetch_policy=ParallelFetchPolicy(disable_cache_fallback=True)
                        )
                    )
                ),
            ),
            policy,
            "caller:disable_cache_fallback",
        ),
    ]
    for req, pol, expected_reason in blocked_cached_cases:
        dec = evaluate_search_policy(req, policy=pol, account_id=acct, project_id=proj)
        assert dec.allow_read is False
        assert dec.allow_write is False
        assert dec.allow_upstream is False
        assert dec.cache_mode is CacheMode.CACHED
        assert dec.bypass_reason == expected_reason
        assert dec.read_scopes == ()
        assert dec.write_scope == ""


def test_evaluate_fetch_policy_auto_live_and_cached_modes() -> None:
    acct, proj = uuid4(), uuid4()
    policy = EffectiveCachePolicy(
        cache_enabled=True,
        fetch_cache_ttl_seconds=3600,
        cache_scope=CacheScope.PROJECT,
    )

    # AUTO eligible
    d_ok = evaluate_fetch_policy(
        FetchRequest(url="https://example.com/a"),
        policy=policy,
        account_id=acct,
        project_id=proj,
    )
    assert d_ok.allow_read is True
    assert d_ok.allow_write is True
    assert d_ok.allow_upstream is True
    assert d_ok.cache_mode is CacheMode.AUTO
    assert d_ok.bypass_reason is None
    assert d_ok.effective_ttl_seconds == 3600
    assert d_ok.allow_semantic is False
    assert d_ok.read_scopes == (f"project:{acct}:{proj}",)
    assert d_ok.write_scope == f"project:{acct}:{proj}"

    # AUTO hard bypasses
    hard_cases = [
        (
            FetchRequest(url="https://example.com/a"),
            policy.model_copy(update={"cache_enabled": False}),
            "cache_disabled",
        ),
        (
            FetchRequest(url="https://example.com/a"),
            policy.model_copy(update={"fetch_cache_ttl_seconds": 0}),
            "ttl_zero",
        ),
        (
            FetchRequest(url="https://example.com/a", zero_data_retention=True),
            policy,
            "compliance:zdr",
        ),
        (FetchRequest(url="http://10.0.0.5/secret"), policy, "sensitive:private_host"),
        (
            FetchRequest(url="https://user:pass@example.com/doc"),
            policy,
            "sensitive:url_userinfo",
        ),
        (
            FetchRequest(
                url="https://example.com/a",
                provider_options=FetchProviderOptions(exa=ExaFetchOptions(compliance="hipaa")),
            ),
            policy,
            "compliance:hipaa",
        ),
        (
            FetchRequest(
                url="https://example.com/a",
                provider_options=FetchProviderOptions(
                    firecrawl=FirecrawlFetchOptions(profile=FirecrawlProfile(name="logged-in"))
                ),
            ),
            policy,
            "stateful_fetch",
        ),
        (
            FetchRequest(
                url="https://example.com/a",
                provider_options=FetchProviderOptions(
                    firecrawl=FirecrawlFetchOptions(store_in_cache=False)
                ),
            ),
            policy,
            "provider_opt:store_in_cache_false",
        ),
    ]
    for req, pol, expected_reason in hard_cases:
        dec = evaluate_fetch_policy(req, policy=pol, account_id=acct, project_id=proj)
        assert dec.allow_read is False
        assert dec.allow_write is False
        assert dec.allow_upstream is True
        assert dec.bypass_reason == expected_reason

    # AUTO read bypasses (write-through refresh)
    read_bypass_cases = [
        (
            FetchRequest(
                url="https://example.com/a",
                provider_options=FetchProviderOptions(firecrawl=FirecrawlFetchOptions(max_age=0)),
            ),
            "caller:max_age_zero",
            0,
        ),
        (
            FetchRequest(
                url="https://example.com/a",
                provider_options=FetchProviderOptions(you=YouFetchOptions(max_age=0)),
            ),
            "caller:max_age_zero",
            0,
        ),
        (
            FetchRequest(
                url="https://example.com/a",
                provider_options=FetchProviderOptions(tinyfish=TinyfishFetchOptions(ttl=0)),
            ),
            "caller:max_age_zero",
            0,
        ),
        (
            FetchRequest(
                url="https://example.com/a",
                provider_options=FetchProviderOptions(exa=ExaFetchOptions(max_age_hours=0)),
            ),
            "caller:max_age_zero",
            0,
        ),
        (
            FetchRequest(
                url="https://example.com/a",
                provider_options=FetchProviderOptions(keenable=KeenableFetchOptions(live=True)),
            ),
            "caller:keenable_live",
            None,
        ),
        (
            FetchRequest(
                url="https://example.com/a",
                provider_options=FetchProviderOptions(
                    tinyfish=TinyfishFetchOptions(if_modified_since="Wed, 21 Oct 2026 07:28:00 GMT")
                ),
            ),
            "caller:if_modified_since",
            None,
        ),
        (
            FetchRequest(
                url="https://example.com/a",
                provider_options=FetchProviderOptions(
                    parallel=ParallelFetchOptions(
                        advanced_settings=ParallelExtractSettings(
                            fetch_policy=ParallelFetchPolicy(disable_cache_fallback=True)
                        )
                    )
                ),
            ),
            "caller:disable_cache_fallback",
            None,
        ),
    ]
    for req, expected_reason, expected_age in read_bypass_cases:
        dec = evaluate_fetch_policy(req, policy=policy, account_id=acct, project_id=proj)
        assert dec.allow_read is False
        assert dec.allow_write is True
        assert dec.allow_upstream is True
        assert dec.bypass_reason == expected_reason
        assert dec.read_scopes == ()
        assert dec.write_scope == f"project:{acct}:{proj}"
        assert dec.caller_max_age_seconds == expected_age

    # Positive caller_max_age_seconds across providers (Firecrawl ms/s, You, TinyFish, Exa)
    d_ms = evaluate_fetch_policy(
        FetchRequest(
            url="https://example.com/a",
            provider_options=FetchProviderOptions(
                firecrawl=FirecrawlFetchOptions(max_age=240_000),
                you=YouFetchOptions(max_age=300),
                tinyfish=TinyfishFetchOptions(ttl=500, if_none_match='"etag1"'),
                exa=ExaFetchOptions(max_age_hours=1),
                parallel=ParallelFetchOptions(
                    advanced_settings=ParallelExtractSettings(
                        fetch_policy=ParallelFetchPolicy(max_age_seconds=900)
                    )
                ),
            ),
        ),
        policy=policy,
        account_id=acct,
        project_id=proj,
    )
    assert d_ms.allow_read is True and d_ms.allow_write is True
    assert d_ms.caller_max_age_seconds == 240

    d_sec = evaluate_fetch_policy(
        FetchRequest(
            url="https://example.com/a",
            provider_options=FetchProviderOptions(
                firecrawl=FirecrawlFetchOptions(max_age=90_000),
                exa=ExaFetchOptions(max_age_hours=-1),
            ),
        ),
        policy=policy,
        account_id=acct,
        project_id=proj,
    )
    assert d_sec.allow_read is True and d_sec.caller_max_age_seconds == 90

    # CacheMode.LIVE always bypasses cache and allows upstream
    d_live = evaluate_fetch_policy(
        FetchRequest(url="https://example.com/a", cache_mode=CacheMode.LIVE),
        policy=policy,
        account_id=acct,
        project_id=proj,
    )
    assert d_live.allow_read is False
    assert d_live.allow_write is False
    assert d_live.allow_upstream is True
    assert d_live.cache_mode is CacheMode.LIVE
    assert d_live.bypass_reason == "cache_mode_live"

    # CacheMode.CACHED eligible: read-only, never writes or calls upstream
    d_cached = evaluate_fetch_policy(
        FetchRequest(
            url="https://example.com/a",
            cache_mode=CacheMode.CACHED,
            provider_options=FetchProviderOptions(you=YouFetchOptions(max_age=120)),
        ),
        policy=policy,
        account_id=acct,
        project_id=proj,
    )
    assert d_cached.allow_read is True
    assert d_cached.allow_write is False
    assert d_cached.allow_upstream is False
    assert d_cached.cache_mode is CacheMode.CACHED
    assert d_cached.bypass_reason is None
    assert d_cached.read_scopes == (f"project:{acct}:{proj}",)
    assert d_cached.write_scope == ""
    assert d_cached.caller_max_age_seconds == 120

    # CacheMode.CACHED blocked cases: never reads, writes, or triggers upstream
    cached_blocked = [
        (
            FetchRequest(url="https://example.com/a", cache_mode=CacheMode.CACHED),
            policy.model_copy(update={"cache_enabled": False}),
            "cache_disabled",
        ),
        (
            FetchRequest(url="https://example.com/a", cache_mode=CacheMode.CACHED),
            policy.model_copy(update={"fetch_cache_ttl_seconds": 0}),
            "ttl_zero",
        ),
        (
            FetchRequest(
                url="https://example.com/a",
                cache_mode=CacheMode.CACHED,
                zero_data_retention=True,
            ),
            policy,
            "compliance:zdr",
        ),
        (
            FetchRequest(url="http://169.254.169.254/latest", cache_mode=CacheMode.CACHED),
            policy,
            "sensitive:private_host",
        ),
        (
            FetchRequest(
                url="https://example.com/a",
                cache_mode=CacheMode.CACHED,
                provider_options=FetchProviderOptions(firecrawl=FirecrawlFetchOptions(max_age=0)),
            ),
            policy,
            "caller:max_age_zero",
        ),
        (
            FetchRequest(
                url="https://example.com/a",
                cache_mode=CacheMode.CACHED,
                provider_options=FetchProviderOptions(keenable=KeenableFetchOptions(live=True)),
            ),
            policy,
            "caller:keenable_live",
        ),
        (
            FetchRequest(
                url="https://example.com/a",
                cache_mode=CacheMode.CACHED,
                provider_options=FetchProviderOptions(
                    tinyfish=TinyfishFetchOptions(if_modified_since="Wed, 21 Oct 2026 07:28:00 GMT")
                ),
            ),
            policy,
            "caller:if_modified_since",
        ),
        (
            FetchRequest(
                url="https://example.com/a",
                cache_mode=CacheMode.CACHED,
                provider_options=FetchProviderOptions(
                    parallel=ParallelFetchOptions(
                        advanced_settings=ParallelExtractSettings(
                            fetch_policy=ParallelFetchPolicy(disable_cache_fallback=True)
                        )
                    )
                ),
            ),
            policy,
            "caller:disable_cache_fallback",
        ),
    ]
    for req, pol, expected_reason in cached_blocked:
        dec = evaluate_fetch_policy(req, policy=pol, account_id=acct, project_id=proj)
        assert dec.allow_read is False
        assert dec.allow_write is False
        assert dec.allow_upstream is False
        assert dec.cache_mode is CacheMode.CACHED
        assert dec.bypass_reason == expected_reason
        assert dec.read_scopes == ()
        assert dec.write_scope == ""


def test_firecrawl_max_age_converts_milliseconds_monotonically_without_cliff() -> None:
    acct, proj = uuid4(), uuid4()
    policy = EffectiveCachePolicy(cache_enabled=True, cache_ttl_seconds=300)
    expected_ms_to_s = (
        (0, 0),
        (500, 0),
        (999, 0),
        (1_000, 1),
        (5_000, 5),
        (60_000, 60),
        (86_400, 86),
        (86_401, 86),
        (3_600_000, 3_600),
    )

    fetch_ages: list[int] = []
    search_ages: list[int] = []
    for raw_ms, expected_s in expected_ms_to_s:
        d_fetch = evaluate_fetch_policy(
            FetchRequest(
                url="https://example.com/a",
                provider_options=FetchProviderOptions(
                    firecrawl=FirecrawlFetchOptions(max_age=raw_ms)
                ),
            ),
            policy=policy,
            account_id=acct,
            project_id=proj,
        )
        d_search = evaluate_search_policy(
            SearchRequest(
                query="rust docs",
                provider_options=SearchProviderOptions(
                    firecrawl=FirecrawlSearchOptions(
                        scrape_options=FirecrawlScrapeOptions(max_age=raw_ms)
                    )
                ),
            ),
            policy=policy,
            account_id=acct,
            project_id=proj,
        )
        for dec in (d_fetch, d_search):
            assert dec.caller_max_age_seconds == expected_s
            assert dec.allow_write is True
            assert dec.allow_upstream is True
            if expected_s == 0:
                assert dec.allow_read is False
                assert dec.bypass_reason == "caller:max_age_zero"
            else:
                assert dec.allow_read is True
                assert dec.bypass_reason is None
        assert d_fetch.caller_max_age_seconds is not None
        assert d_search.caller_max_age_seconds is not None
        fetch_ages.append(d_fetch.caller_max_age_seconds)
        search_ages.append(d_search.caller_max_age_seconds)

    assert fetch_ages == sorted(fetch_ages)
    assert search_ages == sorted(search_ages)


def test_you_extraction_source_fetch_is_hard_bypass_and_other_you_options_stay_cacheable() -> None:
    acct, proj = uuid4(), uuid4()
    policy = EffectiveCachePolicy(cache_enabled=True, cache_ttl_seconds=300)

    req_live = SearchRequest(
        query="rust docs",
        provider_options=SearchProviderOptions(
            you=YouSearchOptions(extraction=YouExtractionOptions(mode="full_page", source="fetch"))
        ),
    )
    d_auto = evaluate_search_policy(req_live, policy=policy, account_id=acct, project_id=proj)
    assert d_auto.allow_read is False
    assert d_auto.allow_write is False
    assert d_auto.allow_upstream is True
    assert d_auto.bypass_reason == "caller:you_live_fetch"
    assert d_auto.read_scopes == ()
    assert d_auto.write_scope == ""

    d_cached = evaluate_search_policy(
        req_live.model_copy(update={"cache_mode": CacheMode.CACHED}),
        policy=policy,
        account_id=acct,
        project_id=proj,
    )
    assert d_cached.allow_read is False
    assert d_cached.allow_write is False
    assert d_cached.allow_upstream is False
    assert d_cached.bypass_reason == "caller:you_live_fetch"

    for you_opts in (
        YouSearchOptions(country="US"),
        YouSearchOptions(extraction=YouExtractionOptions(mode="full_page", source="cache")),
        YouSearchOptions(extraction=YouExtractionOptions(mode="full_page", source="blend")),
    ):
        dec = evaluate_search_policy(
            SearchRequest(query="rust docs", provider_options=SearchProviderOptions(you=you_opts)),
            policy=policy,
            account_id=acct,
            project_id=proj,
        )
        assert dec.allow_read is True
        assert dec.allow_write is True
        assert dec.bypass_reason is None


def test_cached_mode_with_project_private_write_preserves_scope_order_without_writes() -> None:
    acct, proj = uuid4(), uuid4()
    policy = EffectiveCachePolicy(
        cache_enabled=True,
        cache_semantic_enabled=True,
        cache_ttl_seconds=300,
        fetch_cache_ttl_seconds=1800,
        cache_scope=CacheScope.PROJECT_PRIVATE_WRITE,
    )
    expected_reads = (f"project:{acct}:{proj}", f"account:{acct}")

    d_search = evaluate_search_policy(
        SearchRequest(query="python asyncio", cache_mode=CacheMode.CACHED),
        policy=policy,
        account_id=acct,
        project_id=proj,
    )
    assert d_search.allow_read is True
    assert d_search.allow_write is False
    assert d_search.allow_upstream is False
    assert d_search.cache_mode is CacheMode.CACHED
    assert d_search.read_scopes == expected_reads
    assert d_search.write_scope == ""

    d_fetch = evaluate_fetch_policy(
        FetchRequest(url="https://example.com/guide", cache_mode=CacheMode.CACHED),
        policy=policy,
        account_id=acct,
        project_id=proj,
    )
    assert d_fetch.allow_read is True
    assert d_fetch.allow_write is False
    assert d_fetch.allow_upstream is False
    assert d_fetch.cache_mode is CacheMode.CACHED
    assert d_fetch.read_scopes == expected_reads
    assert d_fetch.write_scope == ""


def test_policy_and_hashing_never_mutate_caller_provider_options() -> None:
    acct, proj = uuid4(), uuid4()
    policy = EffectiveCachePolicy(cache_enabled=True, cache_ttl_seconds=300)

    raw_search_opts: dict[str, Any] = {
        "exa": {
            "output_schema": {"type": "object", "required": ["title"]},
            "contents": {"text": {}, "max_age_hours": 0},
        },
        "firecrawl": {
            "scrape_options": {"formats": ["markdown"], "redact_pii": {}, "max_age": 60_000}
        },
        "parallel": {
            "advanced_settings": {
                "fetch_policy": {"max_age_seconds": 600, "disable_cache_fallback": True}
            }
        },
    }
    raw_fetch_opts: dict[str, Any] = {
        "firecrawl": {
            "formats": [{"type": "json", "schema": {"type": "object", "required": ["id"]}}],
            "redact_pii": {},
            "max_age": 60_000,
        },
        "parallel": {
            "advanced_settings": {
                "fetch_policy": {"max_age_seconds": 600, "disable_cache_fallback": True},
                "full_content": {},
            }
        },
    }
    search_snapshot = deepcopy(raw_search_opts)
    fetch_snapshot = deepcopy(raw_fetch_opts)

    search_req = SearchRequest.model_validate(
        {"query": "qdrant", "provider_options": raw_search_opts}
    )
    fetch_req = FetchRequest.model_validate(
        {"url": "https://example.com/doc", "provider_options": raw_fetch_opts}
    )
    search_dump_before = deepcopy(search_req.model_dump())
    fetch_dump_before = deepcopy(fetch_req.model_dump())

    search_context_hash(search_req, provider_key="firecrawl")
    evaluate_search_policy(search_req, policy=policy, account_id=acct, project_id=proj)
    fetch_extraction_profile_hash(fetch_req, provider_key="firecrawl")
    evaluate_fetch_policy(fetch_req, policy=policy, account_id=acct, project_id=proj)

    assert raw_search_opts == search_snapshot
    assert raw_fetch_opts == fetch_snapshot
    assert search_req.model_dump() == search_dump_before
    assert fetch_req.model_dump() == fetch_dump_before


def test_firecrawl_empty_actions_and_headers_preserved_without_stateful_bypass() -> None:
    acct, proj = uuid4(), uuid4()
    policy = EffectiveCachePolicy(cache_enabled=True, fetch_cache_ttl_seconds=3600)

    f_none = FetchRequest(url="https://example.com")
    f_empty_fc = FetchRequest(
        url="https://example.com",
        provider_options=FetchProviderOptions(firecrawl=FirecrawlFetchOptions()),
    )
    f_empty_actions = FetchRequest(
        url="https://example.com",
        provider_options=FetchProviderOptions(firecrawl=FirecrawlFetchOptions(actions=())),
    )
    f_empty_actions_max_age = FetchRequest(
        url="https://example.com",
        provider_options=FetchProviderOptions(
            firecrawl=FirecrawlFetchOptions(actions=(), max_age=0)
        ),
    )
    f_empty_headers = FetchRequest(
        url="https://example.com",
        provider_options=FetchProviderOptions(firecrawl=FirecrawlFetchOptions(headers={})),
    )
    f_empty_headers_max_age = FetchRequest(
        url="https://example.com",
        provider_options=FetchProviderOptions(
            firecrawl=FirecrawlFetchOptions(headers={}, max_age=0)
        ),
    )

    h_none = fetch_extraction_profile_hash(f_none, provider_key="firecrawl")
    h_empty_fc = fetch_extraction_profile_hash(f_empty_fc, provider_key="firecrawl")
    h_actions = fetch_extraction_profile_hash(f_empty_actions, provider_key="firecrawl")
    h_headers = fetch_extraction_profile_hash(f_empty_headers, provider_key="firecrawl")
    assert len({h_none, h_empty_fc, h_actions, h_headers}) == 4
    assert (
        fetch_extraction_profile_hash(f_empty_actions_max_age, provider_key="firecrawl")
        == h_actions
    )
    assert (
        fetch_extraction_profile_hash(f_empty_headers_max_age, provider_key="firecrawl")
        == h_headers
    )

    for req in (f_empty_actions, f_empty_headers):
        dec = evaluate_fetch_policy(req, policy=policy, account_id=acct, project_id=proj)
        assert dec.allow_read is True
        assert dec.allow_write is True
        assert dec.bypass_reason is None


def test_serper_cache_key_retention_and_sec05_l2_semantic_guard() -> None:
    acct, proj = uuid4(), uuid4()
    policy = EffectiveCachePolicy(
        cache_enabled=True,
        cache_semantic_enabled=True,
        cache_ttl_seconds=300,
    )
    base = SearchRequest(query="coffee shops")
    variants = [
        SearchRequest(
            query="coffee shops",
            provider_options=SearchProviderOptions(
                serper=SerperSearchOptions(search_type="places")
            ),
        ),
        SearchRequest(
            query="coffee shops",
            provider_options=SearchProviderOptions(serper=SerperSearchOptions(page=2)),
        ),
        SearchRequest(
            query="coffee shops",
            provider_options=SearchProviderOptions(serper=SerperSearchOptions(gl="gb")),
        ),
        SearchRequest(
            query="coffee shops",
            provider_options=SearchProviderOptions(serper=SerperSearchOptions(hl="fr")),
        ),
        SearchRequest(
            query="coffee shops",
            provider_options=SearchProviderOptions(
                serper=SerperSearchOptions(location="Austin, TX")
            ),
        ),
        SearchRequest(
            query="coffee shops",
            provider_options=SearchProviderOptions(
                serper=SerperSearchOptions(ll="@30.26,-97.74,14z")
            ),
        ),
    ]
    hashes = [search_context_hash(r, provider_key="serper") for r in (base, *variants)]
    assert len(set(hashes)) == len(hashes)

    # SEC-05: page or geo params disable L2 semantic matching while keeping L1 exact caching.
    for req in variants[1:]:
        dec = evaluate_search_policy(req, policy=policy, account_id=acct, project_id=proj)
        assert dec.allow_read is True
        assert dec.allow_write is True
        assert dec.allow_semantic is False

    # Plain search_type without page or geo keeps L2 semantic eligible.
    dec_plain = evaluate_search_policy(variants[0], policy=policy, account_id=acct, project_id=proj)
    assert dec_plain.allow_semantic is True


def test_resolve_qdrant_collection_name_isolation_and_bounds() -> None:
    import re

    from polyweb.services.cache_policy import resolve_qdrant_collection_name

    pat = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
    assert resolve_qdrant_collection_name("polyweb_cache", None) == "polyweb_cache"
    assert resolve_qdrant_collection_name("polyweb_cache", "   ") == "polyweb_cache"

    fp1 = embedding_fingerprint(model_id="text-embedding-3-small", dimensions=512)
    fp2 = embedding_fingerprint(model_id="text-embedding-3-small", dimensions=1536)
    fp3 = embedding_fingerprint(model_id="bge-m3", dimensions=512)
    assert fp1 and fp2 and fp3
    c1 = resolve_qdrant_collection_name("polyweb_cache", fp1)
    c2 = resolve_qdrant_collection_name("polyweb_cache", fp2)
    c3 = resolve_qdrant_collection_name("polyweb_cache", fp3)
    assert c1 == f"polyweb_cache_{fp1}"
    assert len({c1, c2, c3}) == 3

    # Non-hex16 fingerprint hashes deterministically to 16 lowercase hex chars.
    hashed = resolve_qdrant_collection_name("col", "UPPER_OR_CUSTOM_FP")
    assert pat.fullmatch(hashed) and hashed.startswith("col_") and len(hashed) == 20

    # Long (>111 char) base name truncates safely, strips trailing separators, never creates '..'.
    long_base = "a" * 110 + "...---___" + "b" * 20
    c_long = resolve_qdrant_collection_name(long_base, fp1)
    assert len(c_long) <= 128 and pat.fullmatch(c_long) and ".." not in c_long
    assert c_long == f"{'a' * 110}_{fp1}"
    assert resolve_qdrant_collection_name("._-", fp1) == f"c_{fp1}"
