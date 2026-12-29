"""Unit tests for ScrapeCreators local and upstream caching with provenance (POLYWEBMCP-165)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from pydantic import AnyHttpUrl, ValidationError

from polyweb.adapters._scrapecreators_fetch_dispatch import (
    build_scrapecreators_fetch_request,
    override_scrapecreators_cache_max_age,
)
from polyweb.configuration.provider_config import default_enable_mask
from polyweb.models.cache import (
    CacheEventRecord,
    CacheHitTier,
    CacheMode,
    CacheOrigin,
    CacheScope,
    CacheVolatilityTier,
    DocumentCacheEntry,
    EffectiveCachePolicy,
    UpstreamCacheObservation,
)
from polyweb.models.contracts import (
    FetchedDocument,
    FetchRequest,
    FetchResponse,
    RoutingMode,
    RoutingPreference,
    SearchRequest,
    SearchResponse,
    SearchResult,
    UnitKind,
    UsageEvent,
    UsageOperation,
)
from polyweb.models.observability import ActorType, ExecutionAttribution
from polyweb.models.projects import ExecutionSettings, ProjectSettingsDocument
from polyweb.models.provider_names import ProviderName
from polyweb.models.provider_options import (
    FetchProviderOptions,
    ScrapeCreatorsFetchOptions,
    ScrapeCreatorsSearchOptions,
    SearchProviderOptions,
)
from polyweb.models.scrapecreators.inventory import ALL_ROUTES, ROUTE_BY_ID
from polyweb.models.settings import (
    SystemExecutionDefaults,
    SystemSettingsDocument,
    resolve_cache_policy,
)
from polyweb.persistence.cache.sqlite_schema import CACHE_SCHEMA_VERSION, ensure_cache_database
from polyweb.persistence.cache.sqlite_store import SQLiteCacheStore
from polyweb.services import cache_policy as cp
from polyweb.services import cache_provenance as prov
from polyweb.services import cache_volatility as vol
from polyweb.services import scrapecreators_cache as sc
from polyweb.services.cache_service import CacheService

NOW = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)
ACC = UUID("00000000-0000-4000-8000-000000000001")
PROJ_A = UUID("11111111-1111-4111-8111-111111111111")
PROJ_B = UUID("22222222-2222-4222-8222-222222222222")
ATTR_A = ExecutionAttribution(project_id=PROJ_A, actor_type=ActorType.HUMAN, actor_id=ACC)
ATTR_B = ExecutionAttribution(project_id=PROJ_B, actor_type=ActorType.HUMAN, actor_id=ACC)

_SC_ROUTE = RoutingPreference(mode=RoutingMode.REQUIRE, providers=["scrapecreators"])


def _sc_fetch(
    url: str,
    *,
    opts: ScrapeCreatorsFetchOptions | None = None,
    cache_mode: CacheMode = CacheMode.AUTO,
    routing: RoutingPreference = _SC_ROUTE,
) -> FetchRequest:
    po = FetchProviderOptions(scrapecreators=opts) if opts is not None else None
    return FetchRequest(
        url=AnyHttpUrl(url),
        routing=routing,
        provider_options=po,
        cache_mode=cache_mode,
    )


def _sc_search(
    query: str = "creator analytics",
    *,
    opts: ScrapeCreatorsSearchOptions | None = None,
    country_code: str | None = None,
    language: str | None = None,
    cache_mode: CacheMode = CacheMode.AUTO,
    routing: RoutingPreference = _SC_ROUTE,
) -> SearchRequest:
    po = SearchProviderOptions(scrapecreators=opts) if opts is not None else None
    return SearchRequest(
        query=query,
        country_code=country_code,
        language=language,
        routing=routing,
        provider_options=po,
        cache_mode=cache_mode,
    )


def test_scrapecreators_defaults_globally_enabled() -> None:
    """ScrapeCreators defaults to ALL_BITS (7); keyed-only so 0 traffic until bound."""
    assert default_enable_mask(ProviderName.SCRAPECREATORS) == 7


# ------------------------------------------- Parent Freshness Algorithm & 34-Route Support Matrix


@pytest.mark.parametrize(
    ("effective_ttl", "caller_max_age", "expected"),
    [
        (0, None, None),
        (43_200, None, None),  # 12h -> omit
        (86_399, None, None),  # < 1d -> omit
        (86_400, None, "1d"),  # 1d -> 1d
        (432_000, None, "3d"),  # 5d -> 3d
        (864_000, None, "7d"),  # 10d -> 7d
        (1_728_000, None, "14d"),  # 20d -> 14d
        (2_592_000, None, "30d"),  # 30d -> 30d
        (2_592_000, 0, None),  # explicit 0 -> omit
        (2_592_000, 43_200, None),  # caller 12h < 1d -> omit
        (2_592_000, 432_000, "3d"),  # min(30d, 5d) = 5d -> 3d
        (432_000, 2_592_000, "3d"),  # min(5d, 30d) = 5d -> 3d
        (1_728_000, 864_000, "7d"),  # min(20d, 10d) = 10d -> 7d
    ],
)
def test_parent_freshness_algorithm_bucket_selection(
    effective_ttl: int, caller_max_age: int | None, expected: str | None
) -> None:
    desc = ROUTE_BY_ID["youtube.transcript"]
    policy = EffectiveCachePolicy(
        cache_enabled=True,
        scrapecreators_upstream_cache_enabled=True,
        scrapecreators_fetch_cache_ttl_seconds=2_592_000,
    )
    selected = sc.select_upstream_cache_max_age(
        desc,
        policy=policy,
        cache_mode=CacheMode.AUTO,
        effective_ttl_seconds=effective_ttl,
        caller_max_age_seconds=caller_max_age,
    )
    assert selected == expected


def test_upstream_cache_opt_in_modes_and_download_media_guards() -> None:
    desc = ROUTE_BY_ID["twitter.profile"]
    default_policy = EffectiveCachePolicy()
    assert default_policy.scrapecreators_upstream_cache_enabled is False
    assert (
        sc.select_upstream_cache_max_age(
            desc, policy=default_policy, cache_mode=CacheMode.AUTO, effective_ttl_seconds=86_400
        )
        is None
    )

    enabled = EffectiveCachePolicy(scrapecreators_upstream_cache_enabled=True)
    assert (
        sc.select_upstream_cache_max_age(
            desc, policy=enabled, cache_mode=CacheMode.LIVE, effective_ttl_seconds=86_400
        )
        is None
    )
    assert (
        sc.select_upstream_cache_max_age(
            desc, policy=enabled, cache_mode=CacheMode.CACHED, effective_ttl_seconds=86_400
        )
        is None
    )
    assert (
        sc.select_upstream_cache_max_age(
            ROUTE_BY_ID["instagram.post"],
            policy=enabled,
            cache_mode=CacheMode.AUTO,
            effective_ttl_seconds=259_200,
            download_media=True,
        )
        is None
    )
    disabled_cache = EffectiveCachePolicy(
        cache_enabled=False, scrapecreators_upstream_cache_enabled=True
    )
    assert (
        sc.select_upstream_cache_max_age(
            desc, policy=disabled_cache, cache_mode=CacheMode.AUTO, effective_ttl_seconds=86_400
        )
        is None
    )


def test_34_route_enabled_fetch_cache_max_age_support_matrix() -> None:
    policy = EffectiveCachePolicy(
        cache_enabled=True,
        scrapecreators_upstream_cache_enabled=True,
        scrapecreators_fetch_cache_ttl_seconds=2_592_000,
    )
    supported_ids: list[str] = []
    for route in ALL_ROUTES:
        chosen = sc.select_upstream_cache_max_age(
            route,
            policy=policy,
            cache_mode=CacheMode.AUTO,
            effective_ttl_seconds=2_592_000,
        )
        if (
            route.exposure == "enabled"
            and route.primitive == "fetch"
            and (route.freshness.supports_cache_max_age)
        ):
            assert chosen == "30d", route.route_id
            supported_ids.append(route.route_id)
        else:
            assert chosen is None, f"unexpected cache_max_age on {route.route_id}"

    assert len(supported_ids) == 34
    assert "creator_tools.find_social_profiles" not in supported_ids
    assert "creator_tools.find_creator_emails" not in supported_ids


def test_wire_override_context_controls_cache_max_age_without_request_mutation() -> None:
    req = _sc_fetch(
        "https://x.com/acme",
        opts=ScrapeCreatorsFetchOptions(cache_max_age="7d"),
    )
    # Direct dispatch without override preserves caller option.
    assert build_scrapecreators_fetch_request(req).query_params.get("cache_max_age") == "7d"
    # Policy override can strip cache_max_age without mutating request.
    with override_scrapecreators_cache_max_age(None):
        assert "cache_max_age" not in build_scrapecreators_fetch_request(req).query_params
    # Policy override can inject a narrower bucket without mutating request.
    with override_scrapecreators_cache_max_age("3d"):
        assert build_scrapecreators_fetch_request(req).query_params.get("cache_max_age") == "3d"
    assert req.provider_options is not None
    assert req.provider_options.scrapecreators is not None
    assert req.provider_options.scrapecreators.cache_max_age == "7d"


# ------------------------------------- Extended Fetch TTL Scoping & Provider Invariance


def test_settings_and_policy_extend_ttl_only_for_scrapecreators() -> None:
    defaults = SystemExecutionDefaults()
    assert defaults.fetch_cache_ttl_seconds == 3600
    assert defaults.scrapecreators_fetch_cache_ttl_seconds == 604_800
    assert defaults.scrapecreators_upstream_cache_enabled is False

    # Strict validators reject booleans, strings, and out-of-range values.
    with pytest.raises(ValidationError):
        ExecutionSettings(scrapecreators_fetch_cache_ttl_seconds=True)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        ExecutionSettings(scrapecreators_fetch_cache_ttl_seconds=2_592_001)
    with pytest.raises(ValidationError):
        ExecutionSettings(scrapecreators_upstream_cache_enabled="yes")  # type: ignore[arg-type]

    # Unrelated fetch_cache_ttl_seconds ceiling remains strictly 86400s (1d).
    with pytest.raises(ValidationError):
        ExecutionSettings(fetch_cache_ttl_seconds=86_401)

    resolved = resolve_cache_policy(
        system=SystemSettingsDocument(revision=1),
        project=ProjectSettingsDocument(
            execution=ExecutionSettings(
                scrapecreators_upstream_cache_enabled=True,
                scrapecreators_fetch_cache_ttl_seconds=2_592_000,
            )
        ),
    )
    assert resolved.fetch_cache_ttl_seconds == 3600
    assert resolved.scrapecreators_upstream_cache_enabled is True
    assert resolved.scrapecreators_fetch_cache_ttl_seconds == 2_592_000


@pytest.mark.parametrize(
    "provider",
    ["exa", "firecrawl", "tavily", "serper", "parallel", "tinyfish", "you", "keenable"],
)
def test_unrelated_providers_fetch_ttl_unchanged_by_scrapecreators_policy(provider: str) -> None:
    base_pol = EffectiveCachePolicy(fetch_cache_ttl_seconds=3600)
    sc_zero = EffectiveCachePolicy(
        fetch_cache_ttl_seconds=3600, scrapecreators_fetch_cache_ttl_seconds=0
    )
    sc_30d = EffectiveCachePolicy(
        fetch_cache_ttl_seconds=3600,
        scrapecreators_fetch_cache_ttl_seconds=2_592_000,
        scrapecreators_upstream_cache_enabled=True,
    )
    req = FetchRequest(
        url=AnyHttpUrl("https://docs.example.com/guide"),
        routing=RoutingPreference(mode=RoutingMode.REQUIRE, providers=[provider]),
    )
    d_base = cp.evaluate_fetch_policy(
        req, policy=base_pol, account_id=ACC, project_id=PROJ_A, provider_key=provider
    )
    d_zero = cp.evaluate_fetch_policy(
        req, policy=sc_zero, account_id=ACC, project_id=PROJ_A, provider_key=provider
    )
    d_30d = cp.evaluate_fetch_policy(
        req, policy=sc_30d, account_id=ACC, project_id=PROJ_A, provider_key=provider
    )
    assert d_base == d_zero == d_30d
    assert d_base.effective_ttl_seconds == 3600
    assert vol.resolve_fetch_ttl(CacheVolatilityTier.SEMI_STATIC, policy=sc_30d) == 3600


def test_scrapecreators_volatility_schedule_and_search_cap() -> None:
    pol_30d = EffectiveCachePolicy(
        cache_ttl_seconds=3600,
        cache_ttl_evergreen_seconds=604_800,
        scrapecreators_fetch_cache_ttl_seconds=2_592_000,
    )
    cases = [
        ("https://www.tiktok.com/@creator/live", None, CacheVolatilityTier.REALTIME, 0),
        ("https://www.reddit.com/r/python", None, CacheVolatilityTier.DYNAMIC, 1_800),
        (
            "https://www.instagram.com/p/ABC123/",
            ScrapeCreatorsFetchOptions(resource="comments"),
            CacheVolatilityTier.DYNAMIC,
            3_600,
        ),
        ("https://x.com/acme", None, CacheVolatilityTier.SEMI_STATIC, 86_400),
        ("https://x.com/acme/status/12345", None, CacheVolatilityTier.SEMI_STATIC, 259_200),
        ("https://linktr.ee/acme", None, CacheVolatilityTier.EVERGREEN, 604_800),
        (
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            ScrapeCreatorsFetchOptions(resource="transcript"),
            CacheVolatilityTier.EVERGREEN,
            2_592_000,
        ),
    ]
    for url, opts, exp_tier, exp_ttl in cases:
        cls = sc.classify_scrapecreators_fetch_volatility(_sc_fetch(url, opts=opts), policy=pol_30d)
        assert cls is not None
        assert (cls.category, cls.recommended_ttl_seconds, cls.cacheable) == (
            exp_tier,
            exp_ttl,
            exp_ttl > 0,
        )

    # Capped by project/system scrapecreators_fetch_cache_ttl_seconds (e.g. 5d = 432_000s).
    pol_5d = EffectiveCachePolicy(scrapecreators_fetch_cache_ttl_seconds=432_000)
    tx_cls = sc.classify_scrapecreators_fetch_volatility(
        _sc_fetch(
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            opts=ScrapeCreatorsFetchOptions(resource="transcript"),
        ),
        policy=pol_5d,
    )
    assert tx_cls is not None and tx_cls.recommended_ttl_seconds == 432_000

    # Search TTL capped at 15 min (900s) for ScrapeCreators; tight recency -> REALTIME (0s).
    sc_s = _sc_search("python packaging")
    assert (
        vol.resolve_search_ttl(CacheVolatilityTier.EVERGREEN, policy=pol_30d, request=sc_s) == 900
    )
    tight_s = _sc_search(
        "release", opts=ScrapeCreatorsSearchOptions(platform="google", date_posted="last-day")
    )
    assert vol.has_tight_recency_filter(tight_s) is True
    assert (
        vol.resolve_search_ttl(CacheVolatilityTier.SEMI_STATIC, policy=pol_30d, request=tight_s)
        == 0
    )
    recency_cases = [
        (None, None),
        (ScrapeCreatorsSearchOptions(platform="google"), None),
        (
            ScrapeCreatorsSearchOptions(platform="google", date_posted="last-day"),
            CacheVolatilityTier.REALTIME,
        ),
        (
            ScrapeCreatorsSearchOptions(platform="google", date_posted="last-week"),
            CacheVolatilityTier.DYNAMIC,
        ),
        (
            ScrapeCreatorsSearchOptions(platform="reddit", sort_by="new"),
            CacheVolatilityTier.DYNAMIC,
        ),
        (
            ScrapeCreatorsSearchOptions(platform="google", date_posted="last-month"),
            CacheVolatilityTier.SEMI_STATIC,
        ),
    ]
    for opts, exp_tier in recency_cases:
        assert sc.scrapecreators_search_recency_tier(opts) is exp_tier


# ------------------------------------------- Canonical Aliases, Keys, Project Scope, Semantic Guard


@pytest.mark.parametrize(
    ("url_a", "url_b"),
    [
        ("https://twitter.com/OpenAI", "https://x.com/openai/"),
        ("https://mobile.twitter.com/OpenAI?utm_source=x", "https://x.com/openai"),
        ("https://twitter.com/OpenAI/status/999", "https://x.com/openai/status/999/"),
        ("https://youtu.be/dQw4w9WgXcQ", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
        (
            "https://m.youtube.com/watch?v=dQw4w9WgXcQ",
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        ),
        ("https://old.reddit.com/r/Python/", "https://www.reddit.com/r/python"),
        ("https://old.reddit.com/u/Alice", "https://www.reddit.com/user/alice/"),
        ("https://m.tiktok.com/@Creator", "https://www.tiktok.com/@creator/"),
        ("https://m.instagram.com/Creator/", "https://instagram.com/creator"),
        ("https://threads.net/@Creator", "https://www.threads.com/@creator/"),
        ("https://t.me/s/MyChan", "https://t.me/mychan/"),
        ("https://story.snapchat.com/s/Creator", "https://www.snapchat.com/add/creator"),
        ("https://www.snapchat.com/u/Creator", "https://www.snapchat.com/@creator"),
        ("https://www.github.com/OctoCat/Repo/", "https://github.com/octocat/repo"),
    ],
)
def test_canonical_url_aliases_share_fetch_cache_key(url_a: str, url_b: str) -> None:
    pk = f"scrapecreators:{uuid4()}"
    ra, rb = _sc_fetch(url_a), _sc_fetch(url_b)
    ca, cb = (
        cp.canonical_fetch_url(ra, provider_key=pk),
        cp.canonical_fetch_url(rb, provider_key=pk),
    )
    assert ca == cb
    ha = cp.fetch_extraction_profile_hash(ra, provider_key=pk)
    hb = cp.fetch_extraction_profile_hash(rb, provider_key=pk)
    assert ha == hb


def test_keys_strip_only_freshness_and_retain_binding_route_cursor_geo_and_flags() -> None:
    b1, b2 = f"scrapecreators:{uuid4()}", f"scrapecreators:{uuid4()}"
    r_3d = _sc_fetch("https://x.com/acme", opts=ScrapeCreatorsFetchOptions(cache_max_age="3d"))
    r_7d = _sc_fetch(
        "https://twitter.com/ACME", opts=ScrapeCreatorsFetchOptions(cache_max_age="7d")
    )
    r_explicit_route = _sc_fetch(
        "https://x.com/acme",
        opts=ScrapeCreatorsFetchOptions(platform="twitter", resource="profile"),
    )
    # Freshness stripped after incorporating caller limits -> identical key.
    assert cp.fetch_extraction_profile_hash(r_3d, provider_key=b1) == (
        cp.fetch_extraction_profile_hash(r_7d, provider_key=b1)
    )
    assert cp.fetch_extraction_profile_hash(r_3d, provider_key=b1) == (
        cp.fetch_extraction_profile_hash(r_explicit_route, provider_key=b1)
    )
    pol = EffectiveCachePolicy(cache_scope=CacheScope.ACCOUNT)
    dec_3d = cp.evaluate_fetch_policy(
        r_3d, policy=pol, account_id=ACC, project_id=PROJ_A, provider_key=b1
    )
    dec_7d = cp.evaluate_fetch_policy(
        r_7d, policy=pol, account_id=ACC, project_id=PROJ_A, provider_key=b1
    )
    assert dec_3d.caller_max_age_seconds == 259_200
    assert dec_7d.caller_max_age_seconds == 604_800
    # Project scope forced even under ACCOUNT policy.
    assert dec_3d.read_scopes == (f"project:{ACC}:{PROJ_A}",)
    assert dec_3d.write_scope == f"project:{ACC}:{PROJ_A}"

    # Binding, route, cursor, geo, and output flags all differentiate keys.
    assert cp.fetch_extraction_profile_hash(r_3d, provider_key=b1) != (
        cp.fetch_extraction_profile_hash(r_3d, provider_key=b2)
    )
    r_posts = _sc_fetch("https://x.com/acme", opts=ScrapeCreatorsFetchOptions(resource="posts"))
    r_sub = _sc_fetch("https://www.reddit.com/r/python")
    r_trim = _sc_fetch(
        "https://www.reddit.com/r/python", opts=ScrapeCreatorsFetchOptions(trim=True)
    )
    r_cur1 = _sc_fetch(
        "https://www.reddit.com/r/python", opts=ScrapeCreatorsFetchOptions(cursor="c1")
    )
    r_cur2 = _sc_fetch(
        "https://www.reddit.com/r/python", opts=ScrapeCreatorsFetchOptions(cursor="c2")
    )
    hashes = {
        cp.fetch_extraction_profile_hash(r_3d, provider_key=b1),
        cp.fetch_extraction_profile_hash(r_posts, provider_key=b1),
        cp.fetch_extraction_profile_hash(r_sub, provider_key=b1),
        cp.fetch_extraction_profile_hash(r_trim, provider_key=b1),
        cp.fetch_extraction_profile_hash(r_cur1, provider_key=b1),
        cp.fetch_extraction_profile_hash(r_cur2, provider_key=b1),
    }
    assert len(hashes) == 6

    # Search geo/cursor/output flags also differentiate context hashes.
    s_base = _sc_search("python")
    s_geo = _sc_search("python", opts=ScrapeCreatorsSearchOptions(platform="google", region="GB"))
    s_cur = _sc_search("python", opts=ScrapeCreatorsSearchOptions(platform="google", cursor="2"))
    s_tt = _sc_search("python", opts=ScrapeCreatorsSearchOptions(platform="tiktok"))
    s_hashes = {
        cp.search_context_hash(s_base, provider_key=b1),
        cp.search_context_hash(s_geo, provider_key=b1),
        cp.search_context_hash(s_cur, provider_key=b1),
        cp.search_context_hash(s_tt, provider_key=b1),
    }
    assert len(s_hashes) == 4

    # Instagram shortcodes remain case-sensitive.
    ig_a = cp.canonical_fetch_url(_sc_fetch("https://instagram.com/p/AbCdEf/"), provider_key=b1)
    ig_b = cp.canonical_fetch_url(_sc_fetch("https://instagram.com/p/abcdef/"), provider_key=b1)
    assert ig_a != ig_b


def test_scrapecreators_search_forces_project_scope_and_disables_semantic() -> None:
    pol = EffectiveCachePolicy(cache_scope=CacheScope.ACCOUNT, cache_semantic_enabled=True)
    plain = _sc_search("python async")
    dec_plain = cp.evaluate_search_policy(plain, policy=pol, account_id=ACC, project_id=PROJ_A)
    assert dec_plain.read_scopes == (f"project:{ACC}:{PROJ_A}",)
    assert dec_plain.write_scope == f"project:{ACC}:{PROJ_A}"
    assert dec_plain.allow_semantic is True

    disallowed = [
        _sc_search("python", opts=ScrapeCreatorsSearchOptions(platform="google", cursor="2")),
        _sc_search("python", opts=ScrapeCreatorsSearchOptions(platform="google", page=2)),
        _sc_search("python", country_code="US"),
        _sc_search("python", language="en"),
        _sc_search("python", opts=ScrapeCreatorsSearchOptions(platform="google", region="GB")),
        _sc_search("python", opts=ScrapeCreatorsSearchOptions(platform="tiktok")),
        _sc_search(
            "python", opts=ScrapeCreatorsSearchOptions(platform="linkedin", resource="jobs")
        ),
    ]
    for req in disallowed:
        dec = cp.evaluate_search_policy(req, policy=pol, account_id=ACC, project_id=PROJ_A)
        assert dec.allow_semantic is False, req


# ------------------------------------- Origin Timestamp Anchoring & 0-Credit Separation


def test_origin_timestamp_validation_and_zero_credit_separation() -> None:
    # 0-credit non-cached response is NOT a cache hit.
    empty_ig = UpstreamCacheObservation(
        cached=False, cached_at_raw=None, credits_charged=0, estimated_live_credits=1
    )
    assert sc.is_confirmed_upstream_hit(empty_ig) is False

    # Contradictory billed response with cached=True is NOT a free upstream hit.
    billed = UpstreamCacheObservation(
        cached=True, cached_at_raw="2026-12-20T12:00:00.000Z", credits_charged=1
    )
    assert sc.is_confirmed_upstream_hit(billed) is False

    # Fresh valid origin (2d old under 7d TTL -> 5d left).
    fresh = UpstreamCacheObservation(
        cached=True,
        cached_at_raw=(NOW - timedelta(days=2)).isoformat(),
        credits_charged=0,
        estimated_live_credits=1,
    )
    assert sc.is_confirmed_upstream_hit(fresh) is True
    chk_fresh = sc.validate_upstream_origin_timestamp(fresh, now=NOW, effective_ttl_seconds=604_800)
    assert chk_fresh.status == "valid_fresh" and chk_fresh.can_store_locally is True
    assert chk_fresh.cached_at == NOW - timedelta(days=2)
    assert chk_fresh.expires_at == NOW + timedelta(days=5)

    # Week-old response under 7d TTL -> stale (never receives a fresh week!).
    week_old = UpstreamCacheObservation(
        cached=True,
        cached_at_raw=(NOW - timedelta(days=7)).isoformat(),
        credits_charged=0,
        estimated_live_credits=1,
    )
    chk_stale = sc.validate_upstream_origin_timestamp(
        week_old, now=NOW, effective_ttl_seconds=604_800
    )
    assert chk_stale.status == "stale" and chk_stale.can_store_locally is False
    assert chk_stale.cached_at == NOW - timedelta(days=7)

    # Older than caller_max_age (4d old with 3d caller max) -> stale.
    older_than_caller = UpstreamCacheObservation(
        cached=True,
        cached_at_raw=(NOW - timedelta(days=4)).isoformat(),
        credits_charged=0,
    )
    chk_caller = sc.validate_upstream_origin_timestamp(
        older_than_caller, now=NOW, effective_ttl_seconds=604_800, caller_max_age_seconds=259_200
    )
    assert chk_caller.status == "stale" and chk_caller.can_store_locally is False

    # Future, missing, naive, and malformed origins are rejected from local storage.
    for bad_obs, expected_status in [
        (
            UpstreamCacheObservation(
                cached=True,
                cached_at_raw=(NOW + timedelta(minutes=5)).isoformat(),
                credits_charged=0,
            ),
            "future",
        ),
        (UpstreamCacheObservation(cached=True, cached_at_raw=None, credits_charged=0), "missing"),
        (
            UpstreamCacheObservation(
                cached=True, cached_at_raw="2026-12-20T12:00:00", credits_charged=0
            ),
            "invalid",
        ),
        (
            UpstreamCacheObservation(cached=True, cached_at_raw="not-a-date", credits_charged=0),
            "invalid",
        ),
        (
            UpstreamCacheObservation(cached=True, cached_at_malformed=True, credits_charged=0),
            "invalid",
        ),
    ]:
        chk = sc.validate_upstream_origin_timestamp(bad_obs, now=NOW, effective_ttl_seconds=604_800)
        assert chk.status == expected_status
        assert chk.can_store_locally is False
        assert chk.cached_at is None


# ------------------------------------------- SEC-06 Soft-Block Relaxation vs Sensitive Scrubbing


def test_sec06_soft_block_relaxed_only_for_validated_structured_scrapecreators() -> None:
    captcha_text = (
        "Creator discussing Cloudflare Attention Required! | Cloudflare "
        "and Verify you are human challenges."
    )

    valid_sc_fetch = FetchResponse(
        provider="scrapecreators",
        document=FetchedDocument(
            url=AnyHttpUrl("https://x.com/acme/status/123"),
            content=captcha_text,
            title="Post discussing CAPTCHA",
            fetched_at=NOW,
            metadata={"platform": "twitter", "resource": "post"},
        ),
        provider_metadata={"route_id": "twitter.post", "platform": "twitter", "resource": "post"},
    )
    assert prov.is_cacheable_fetch_response(valid_sc_fetch, ttl_seconds=3600) is True

    valid_sc_search = SearchResponse(
        query="cloudflare discussion",
        provider="scrapecreators",
        results=[
            SearchResult(
                title="Verify you are human UX debate",
                url=AnyHttpUrl("https://www.reddit.com/r/webdev/comments/1/debate"),
                snippet=captcha_text,
            )
        ],
        provider_metadata={
            "route_id": "reddit.search.search",
            "platform": "reddit",
            "resource": "search",
        },
    )
    assert prov.is_cacheable_search_response(valid_sc_search, ttl_seconds=300) is True

    # Non-ScrapeCreators fetch still rejects HTML soft-block pages.
    other_fetch = valid_sc_fetch.model_copy(update={"provider": "exa"})
    assert prov.is_cacheable_fetch_response(other_fetch, ttl_seconds=3600) is False

    # Unvalidated / forged ScrapeCreators metadata still rejects soft-block pages.
    forged_fetch = valid_sc_fetch.model_copy(
        update={
            "provider_metadata": {
                "route_id": "fake.route",
                "platform": "twitter",
                "resource": "post",
            }
        }
    )
    assert prov.is_cacheable_fetch_response(forged_fetch, ttl_seconds=3600) is False

    # Empty content is still rejected even for validated ScrapeCreators.
    empty_sc = valid_sc_fetch.model_copy(
        update={"document": valid_sc_fetch.document.model_copy(update={"content": "   "})}
    )
    assert prov.is_cacheable_fetch_response(empty_sc, ttl_seconds=3600) is False

    # Sensitive secrets and private hosts are STILL rejected on validated ScrapeCreators results.
    secret_sc = valid_sc_fetch.model_copy(
        update={
            "document": valid_sc_fetch.document.model_copy(
                update={"content": "Leak sk-proj-abcdefghijklmnopqrstuvwxyz123456"}
            )
        }
    )
    assert prov.is_cacheable_fetch_response(secret_sc, ttl_seconds=3600) is False

    private_host_sc = valid_sc_fetch.model_copy(
        update={
            "document": valid_sc_fetch.document.model_copy(
                update={"content": "Internal dashboard at http://10.0.0.1/secret"}
            )
        }
    )
    assert prov.is_cacheable_fetch_response(private_host_sc, ttl_seconds=3600) is False


# ------------------------------------------- CacheService Origin Anchoring & SQLite Upgrade


async def test_cache_service_upstream_origin_anchoring_and_no_fresh_week(tmp_path: Path) -> None:
    store = SQLiteCacheStore(tmp_path / "sc-cache.db")
    clock_now = [NOW]
    svc = CacheService(store, clock=lambda: clock_now[0])
    policy = EffectiveCachePolicy(
        cache_enabled=True,
        cache_scope=CacheScope.ACCOUNT,
        scrapecreators_upstream_cache_enabled=True,
        scrapecreators_fetch_cache_ttl_seconds=604_800,  # 7d
    )
    req = _sc_fetch(
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        opts=ScrapeCreatorsFetchOptions(resource="transcript"),
    )
    pk = f"scrapecreators:{uuid4()}"

    # 1. Upstream returns 6-day-old cached response under 7d TTL -> only 1 day remaining locally!
    origin_ts = NOW - timedelta(days=6)
    calls = 0

    async def _up_fresh() -> FetchResponse:
        nonlocal calls
        calls += 1
        return FetchResponse(
            provider="scrapecreators",
            document=FetchedDocument(
                url=AnyHttpUrl("https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
                content="Transcript text",
                fetched_at=clock_now[0],
                metadata={"platform": "youtube", "resource": "transcript"},
            ),
            usage=UsageEvent(
                provider="scrapecreators",
                operation=UsageOperation.FETCH,
                units=Decimal("0"),
                unit_kind=UnitKind.CREDIT,
                observed_at=clock_now[0],
                metadata={"upstream_cached": True},
            ),
            upstream_cache=UpstreamCacheObservation(
                cached=True,
                cached_at_raw=origin_ts.isoformat(),
                credits_charged=0,
                estimated_live_credits=1,
            ),
            provider_metadata={
                "route_id": "youtube.transcript",
                "platform": "youtube",
                "resource": "transcript",
            },
        )

    try:
        r1 = await svc.execute_fetch(
            req,
            policy=policy,
            account_id=ACC,
            attribution=ATTR_A,
            provider_key=pk,
            upstream=_up_fresh,
        )
        assert calls == 1
        assert r1.cache is not None
        assert r1.cache.cached is True
        assert r1.cache.tier is CacheHitTier.UPSTREAM
        assert r1.cache.origin is CacheOrigin.UPSTREAM
        assert r1.cache.cached_at == origin_ts
        assert r1.cache.age_seconds == 6 * 86_400
        assert r1.cache.estimated_savings_usd == Decimal("0.00188")

        # 2. 12 hours later -> local L3 hit preserves origin=UPSTREAM & original cached_at!
        clock_now[0] = NOW + timedelta(hours=12)
        r2 = await svc.execute_fetch(
            req,
            policy=policy,
            account_id=ACC,
            attribution=ATTR_A,
            provider_key=pk,
            upstream=_up_fresh,
        )
        assert calls == 1
        assert r2.cache is not None
        assert r2.cache.cached is True
        assert r2.cache.tier is CacheHitTier.URL
        assert r2.cache.origin is CacheOrigin.UPSTREAM
        assert r2.cache.cached_at == origin_ts
        assert r2.cache.age_seconds == 6 * 86_400 + 12 * 3600

        # 3. Cross-project read misses even though policy.cache_scope is ACCOUNT!
        r_proj_b = await svc.execute_fetch(
            req,
            policy=policy,
            account_id=ACC,
            attribution=ATTR_B,
            provider_key=pk,
            upstream=_up_fresh,
        )
        assert calls == 2
        assert r_proj_b.cache is not None and r_proj_b.cache.tier is CacheHitTier.UPSTREAM

        # 4. 1d+1s after NOW (7d+1s after origin_ts) -> EXPIRED (never got a fresh week!).
        clock_now[0] = NOW + timedelta(days=1, seconds=1)
        r3 = await svc.execute_fetch(
            req,
            policy=policy,
            account_id=ACC,
            attribution=ATTR_A,
            provider_key=pk,
            upstream=_up_fresh,
        )
        assert calls == 3
        # Now origin_ts is > 7d old -> stale -> NOT re-cached and NO paid replay!
        assert r3.cache is not None
        assert r3.cache.tier is CacheHitTier.UPSTREAM
        assert r3.cache.origin is CacheOrigin.UPSTREAM
        assert r3.cache.cached_at == origin_ts
        # Subsequent call still misses locally because stale origin was not stored!
        r4 = await svc.execute_fetch(
            req,
            policy=policy,
            account_id=ACC,
            attribution=ATTR_A,
            provider_key=pk,
            upstream=_up_fresh,
        )
        assert calls == 4
        assert r4.cache is not None and r4.cache.tier is CacheHitTier.UPSTREAM
    finally:
        await svc.aclose()


async def test_sqlite_v1_additive_origin_upgrade_and_metrics_roundtrip(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy-v1-cache.db"
    # Simulate an existing v1 polyweb-cache.db without origin columns.
    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            f"""
            CREATE TABLE cache_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO cache_meta VALUES ('schema_version', '{CACHE_SCHEMA_VERSION}');
            CREATE TABLE exact_search_cache (
                cache_key TEXT PRIMARY KEY, scope TEXT NOT NULL, project_id TEXT NOT NULL,
                account_id TEXT NOT NULL, operation TEXT NOT NULL, provider TEXT NOT NULL,
                normalized_query TEXT NOT NULL, raw_query TEXT NOT NULL, context_hash TEXT NOT NULL,
                cached_limit INTEGER NOT NULL,
                payload_blob BLOB NOT NULL, payload_bytes INTEGER NOT NULL,
                category TEXT NOT NULL DEFAULT 'semi_static', sub_category TEXT,
                pinned INTEGER NOT NULL DEFAULT 0, entry_version INTEGER NOT NULL DEFAULT 1,
                created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
                last_accessed_at INTEGER NOT NULL,
                hit_count INTEGER NOT NULL DEFAULT 0,
                estimated_unit_cost_usd TEXT NOT NULL DEFAULT '0'
            );
            CREATE TABLE document_fetch_cache (
                cache_key TEXT PRIMARY KEY, scope TEXT NOT NULL, project_id TEXT NOT NULL,
                account_id TEXT NOT NULL, provider TEXT NOT NULL, canonical_url TEXT NOT NULL,
                extraction_profile_hash TEXT NOT NULL, max_chars INTEGER,
                payload_blob BLOB NOT NULL, payload_bytes INTEGER NOT NULL, etag TEXT,
                category TEXT NOT NULL DEFAULT 'semi_static', sub_category TEXT,
                pinned INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL, last_accessed_at INTEGER NOT NULL,
                hit_count INTEGER NOT NULL DEFAULT 0,
                estimated_unit_cost_usd TEXT NOT NULL DEFAULT '0'
            );
            CREATE TABLE cache_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT NOT NULL,
                account_id TEXT NOT NULL, operation TEXT NOT NULL, provider TEXT,
                tier TEXT NOT NULL, hit INTEGER NOT NULL, bypass_reason TEXT, category TEXT,
                lookup_ms REAL NOT NULL, model_inference_ms REAL NOT NULL DEFAULT 0.0,
                upstream_ms REAL, estimated_savings_usd TEXT NOT NULL DEFAULT '0',
                query_preview TEXT, observed_at INTEGER NOT NULL
            );
            """
        )

    ensure_cache_database(db_path)
    store = SQLiteCacheStore(db_path)
    try:
        scope = f"project:{ACC}:{PROJ_A}"
        doc = DocumentCacheEntry(
            cache_key="k-upstream",
            scope=scope,
            project_id=PROJ_A,
            account_id=ACC,
            provider="scrapecreators",
            canonical_url="https://x.com/acme",
            extraction_profile_hash="h1",
            payload_json='{"ok":true}',
            payload_bytes=11,
            category=CacheVolatilityTier.SEMI_STATIC,
            origin=CacheOrigin.UPSTREAM,
            created_at=NOW - timedelta(hours=2),
            expires_at=NOW + timedelta(hours=22),
            last_accessed_at=NOW,
            estimated_unit_cost_usd=Decimal("0.00188"),
        )
        assert await store.put_document(doc) is True
        fetched = await store.get_document(
            scopes=(scope,), cache_key_by_scope={scope: "k-upstream"}, now=NOW
        )
        assert fetched is not None and fetched.origin is CacheOrigin.UPSTREAM

        entries, total = await store.list_entries(scope=scope, now=NOW)
        assert total == 1 and entries[0].origin is CacheOrigin.UPSTREAM

        await store.record_events_batch(
            [
                CacheEventRecord(
                    project_id=PROJ_A,
                    account_id=ACC,
                    operation="fetch",
                    provider="scrapecreators",
                    tier=CacheHitTier.UPSTREAM,
                    hit=True,
                    origin=CacheOrigin.UPSTREAM,
                    category=CacheVolatilityTier.SEMI_STATIC,
                    lookup_ms=1.5,
                    upstream_ms=140.0,
                    estimated_savings_usd=Decimal("0.00188"),
                    observed_at=NOW - timedelta(seconds=10),
                )
            ]
        )
        snap = await store.get_metrics_snapshot(scope=scope, now=NOW)
        assert snap.avg_hit_latency_ms == 141.5
        assert snap.total_hits == 1
        assert snap.hits_by_tier == {"upstream": 1}
        assert snap.estimated_savings_usd == Decimal("0.00188")
        assert any(b.upstream_hits == 1 for b in snap.timeline)
    finally:
        await store.aclose()


@pytest.mark.parametrize("sc_ttl", [0, 2592000])
async def test_mixed_auto_preserves_other_provider_cache_policy(
    tmp_path: Path, sc_ttl: int
) -> None:
    store = SQLiteCacheStore(tmp_path / "mixed.db")
    svc = CacheService(store, clock=lambda: NOW)
    policy = EffectiveCachePolicy(
        cache_enabled=True,
        fetch_cache_ttl_seconds=3600,
        scrapecreators_fetch_cache_ttl_seconds=sc_ttl,
        cache_scope=CacheScope.ACCOUNT,
    )
    calls = 0

    async def upstream() -> FetchResponse:
        nonlocal calls
        calls += 1
        return FetchResponse(
            provider="tavily",
            document=FetchedDocument(
                url=AnyHttpUrl("https://www.youtube.com/watch?v=abc"),
                content="Public video",
                fetched_at=NOW,
            ),
        )

    pk_a = f"auto:scrapecreators:{uuid4()},tavily"
    pk_b = f"auto:scrapecreators:{uuid4()},tavily"

    async def prepare_a() -> str:
        return pk_a

    async def prepare_b() -> str:
        return pk_b

    req = FetchRequest(url="https://www.youtube.com/watch?v=abc")
    try:
        first = await svc.execute_fetch(
            req,
            policy=policy,
            account_id=ACC,
            attribution=ATTR_A,
            provider_key="",
            prepare_provider_key=prepare_a,
            upstream=upstream,
        )
        second = await svc.execute_fetch(
            req,
            policy=policy,
            account_id=ACC,
            attribution=ATTR_B,
            provider_key="",
            prepare_provider_key=prepare_b,
            upstream=upstream,
        )
        assert first.cache is not None and first.cache.ttl_seconds <= 3600
        assert second.cache is not None and second.cache.cached
        assert calls == 1
    finally:
        await svc.aclose()


@pytest.mark.parametrize("age", [timedelta(days=10), timedelta(seconds=-1)])
async def test_concurrent_fetches_respect_freshness_and_rejected_origins(
    tmp_path: Path, age: timedelta
) -> None:
    import asyncio

    store = SQLiteCacheStore(tmp_path / "flights.db")
    svc = CacheService(store, clock=lambda: NOW)
    policy = EffectiveCachePolicy(
        cache_enabled=True,
        scrapecreators_upstream_cache_enabled=True,
        scrapecreators_fetch_cache_ttl_seconds=2592000,
    )
    entered, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def upstream() -> FetchResponse:
        nonlocal calls
        calls += 1
        entered.set()
        await release.wait()
        return FetchResponse(
            provider="scrapecreators",
            document=FetchedDocument(
                url=AnyHttpUrl("https://www.youtube.com/watch?v=abc"),
                content="Transcript",
                fetched_at=NOW,
            ),
            upstream_cache=UpstreamCacheObservation(
                cached=True,
                cached_at_raw=(NOW - age).isoformat(),
                credits_charged=0,
                estimated_live_credits=1,
            ),
        )

    async def run(max_age: str | None) -> FetchResponse:
        req = _sc_fetch(
            "https://www.youtube.com/watch?v=abc",
            opts=ScrapeCreatorsFetchOptions(resource="transcript", cache_max_age=max_age),
        )
        return await svc.execute_fetch(
            req,
            policy=policy,
            account_id=ACC,
            attribution=ATTR_A,
            provider_key="scrapecreators:binding",
            upstream=upstream,
        )

    try:
        leader = asyncio.create_task(run(None))
        await entered.wait()
        follower = asyncio.create_task(run("1d" if age.days > 0 else None))
        await asyncio.sleep(0.02)
        release.set()
        _, response = await asyncio.gather(leader, follower)
        if age.days > 0:
            assert calls == 2, "different freshness budgets must not share a flight"
        else:
            assert calls == 1
            assert response.cache is not None and not response.cache.cached
    finally:
        await svc.aclose()


async def test_resolved_bypass_telemetry_suppresses_query_preview(tmp_path: Path) -> None:
    from opentelemetry import trace as ot
    from opentelemetry.sdk.trace import TracerProvider

    from polyweb.infrastructure.observability import OtelObservability, use_observability
    from polyweb.models.observability import TraceSpanName
    from polyweb.services.cache_runtime import CacheOnlyMissError
    from polyweb.services.cache_telemetry import CacheTelemetryBatcher

    store = SQLiteCacheStore(tmp_path / "telemetry.db")
    telemetry = CacheTelemetryBatcher(event_sink=store)
    tp = TracerProvider()
    obs = OtelObservability(tp.get_tracer("t"), tp)
    svc = CacheService(store, clock=lambda: NOW, telemetry=telemetry, observability=obs)
    prep_parents: list[str | None] = []

    async def prepare() -> str:
        prep_parents.append(getattr(ot.get_current_span(), "name", None))
        return "scrapecreators:binding"

    async def upstream() -> FetchResponse:
        return FetchResponse(
            provider="scrapecreators",
            document=FetchedDocument(
                url=AnyHttpUrl("https://x.com/github"), content="Public profile", fetched_at=NOW
            ),
        )

    pol = EffectiveCachePolicy(cache_enabled=True, scrapecreators_fetch_cache_ttl_seconds=0)
    try:
        with use_observability(obs):
            response = await svc.execute_fetch(
                FetchRequest(url="https://x.com/github"),
                policy=pol,
                account_id=ACC,
                attribution=ATTR_A,
                provider_key="",
                prepare_provider_key=prepare,
                upstream=upstream,
            )
            assert response.cache is not None and response.cache.tier is CacheHitTier.BYPASS
            with pytest.raises(CacheOnlyMissError) as err:
                await svc.execute_fetch(
                    FetchRequest(url="https://x.com/github", cache_mode=CacheMode.CACHED),
                    policy=pol,
                    account_id=ACC,
                    attribution=ATTR_A,
                    provider_key="",
                    prepare_provider_key=prepare,
                    upstream=upstream,
                )
        assert err.value.tier is CacheHitTier.BYPASS and err.value.reason == "ttl_zero"
        assert prep_parents == [TraceSpanName.CACHE_LOOKUP, TraceSpanName.CACHE_LOOKUP]
        await telemetry.flush()
        with sqlite3.connect(tmp_path / "telemetry.db") as db:
            assert db.execute(
                "SELECT tier, bypass_reason, query_preview FROM cache_events"
            ).fetchall() == [("bypass", "ttl_zero", None), ("bypass", "ttl_zero", None)]
    finally:
        await svc.aclose()


@pytest.mark.parametrize("provider", ["tavily", "scrapecreators"])
async def test_mixed_search_preserves_actual_provider_scope_and_ttl(
    tmp_path: Path, provider: str
) -> None:
    store = SQLiteCacheStore(tmp_path / "search.db")
    svc = CacheService(store, clock=lambda: NOW)
    policy = EffectiveCachePolicy(
        cache_enabled=True, cache_scope=CacheScope.ACCOUNT, cache_ttl_evergreen_seconds=604800
    )
    calls = 0

    async def upstream() -> SearchResponse:
        nonlocal calls
        calls += 1
        return SearchResponse(
            provider=provider,
            query="what is rust",
            results=[
                SearchResult(
                    title="Rust",
                    url=AnyHttpUrl("https://www.rust-lang.org/"),
                    snippet="A programming language",
                )
            ],
        )

    req = SearchRequest(query="what is rust")
    pk_a = f"auto:scrapecreators:{uuid4()},tavily"
    pk_a_swapped = f"auto:scrapecreators:{uuid4()},tavily"
    pk_b = f"auto:scrapecreators:{uuid4()},tavily"
    try:
        response = await svc.execute_search(
            req,
            policy=policy,
            account_id=ACC,
            attribution=ATTR_A,
            provider_key=pk_a,
            upstream=upstream,
        )
        assert response.cache is not None
        if provider == "scrapecreators":
            assert response.cache.ttl_seconds <= 900
            # Same project & same binding hits; swapped binding or foreign project misses.
            same_a = await svc.execute_search(
                req,
                policy=policy,
                account_id=ACC,
                attribution=ATTR_A,
                provider_key=pk_a,
                upstream=upstream,
            )
            assert same_a.cache is not None and same_a.cache.cached is True and calls == 1
            swapped_a = await svc.execute_search(
                req,
                policy=policy,
                account_id=ACC,
                attribution=ATTR_A,
                provider_key=pk_a_swapped,
                upstream=upstream,
            )
            assert swapped_a.cache is not None and swapped_a.cache.cached is False and calls == 2
        else:
            assert response.cache.ttl_seconds > 900
        res_b = await svc.execute_search(
            req,
            policy=policy,
            account_id=ACC,
            attribution=ATTR_B,
            provider_key=pk_b,
            upstream=upstream,
        )
        assert res_b.cache is not None
        assert res_b.cache.cached is (provider == "tavily")
        assert calls == (3 if provider == "scrapecreators" else 1)
    finally:
        await svc.aclose()


def test_multi_binding_scrapecreators_only_retains_sc_rules() -> None:
    u1, u2 = uuid4(), uuid4()
    multi_auto = f"auto:scrapecreators:{u1},scrapecreators:{u2}"
    multi_req = f"require:scrapecreators:{u1},scrapecreators:{u2}"
    mixed_multi = f"auto:scrapecreators:{u1},scrapecreators:{u2},tavily"
    assert sc.provider_key_includes_scrapecreators(multi_auto) is True
    assert sc.provider_key_includes_scrapecreators(multi_req) is True
    assert sc.provider_key_includes_scrapecreators(mixed_multi) is False
    assert sc.provider_key_has_scrapecreators(mixed_multi) is True
    assert sc.shared_account_provider_key(multi_auto) == multi_auto
    assert sc.shared_account_provider_key(mixed_multi) == "auto:scrapecreators,tavily"
    assert sc.shared_account_provider_key("auto:exa,tavily") == "auto:exa,tavily"

    pol_zero = EffectiveCachePolicy(
        cache_enabled=True,
        cache_scope=CacheScope.ACCOUNT,
        cache_semantic_enabled=True,
        fetch_cache_ttl_seconds=3600,
        scrapecreators_fetch_cache_ttl_seconds=0,
    )
    f_req = FetchRequest(url=AnyHttpUrl("https://twitter.com/OpenAI"))
    dec_f = cp.evaluate_fetch_policy(
        f_req, policy=pol_zero, account_id=ACC, project_id=PROJ_A, provider_key=multi_auto
    )
    assert dec_f.allow_read is False and dec_f.bypass_reason == "ttl_zero"
    assert cp.canonical_fetch_url(f_req, provider_key=multi_auto) == "https://x.com/openai"
    s_req = SearchRequest(query="python", country_code="US")
    dec_s = cp.evaluate_search_policy(
        s_req, policy=pol_zero, account_id=ACC, project_id=PROJ_A, provider_key=multi_auto
    )
    assert dec_s.allow_semantic is False
    assert dec_s.write_scope == f"project:{ACC}:{PROJ_A}"


async def test_execution_service_set_limits_late_binds_cache_pricing_profile(
    tmp_path: Path,
) -> None:
    """ExecutionService(limits=None) + set_limits() propagates live pricing to cache_service."""
    from polyweb.configuration.provider_limits import (
        provider_limit_defaults,
        scrapecreators_price_profile,
    )
    from polyweb.persistence.storage import SQLiteRepository
    from polyweb.services.execution import ExecutionService
    from polyweb.services.provider_limits import ProviderLimitsService

    def _sc_limits(profile: object) -> ProviderLimitsService:
        recs = [
            r.model_copy(update={"conversion_profile": profile})
            for r in provider_limit_defaults()
            if r.provider == "scrapecreators"
        ]
        return ProviderLimitsService(None, records=recs, tier_defaults={})

    from typing import Any, cast

    repo = await SQLiteRepository.open(tmp_path / "late-limits.db")
    svc = ExecutionService(repository=repo, secret_store=cast(Any, object()), limits=None)
    pol = EffectiveCachePolicy(
        cache_enabled=True,
        scrapecreators_upstream_cache_enabled=True,
        scrapecreators_fetch_cache_ttl_seconds=3600,
    )
    try:
        assert svc.cache_service is not None

        async def _upstream(url: str) -> FetchResponse:
            return FetchResponse(
                provider="scrapecreators",
                document=FetchedDocument(url=AnyHttpUrl(url), content="Transcript", fetched_at=NOW),
                usage=UsageEvent(
                    provider="scrapecreators",
                    operation=UsageOperation.FETCH,
                    units=Decimal("0"),
                    unit_kind=UnitKind.CREDIT,
                    cost_usd=Decimal("0"),
                    observed_at=NOW,
                ),
                upstream_cache=UpstreamCacheObservation(
                    cached=True,
                    credits_charged=0,
                    estimated_live_credits=1,
                ),
            )

        svc.set_limits(_sc_limits(scrapecreators_price_profile("business")))
        r_biz = await svc.cache_service.execute_fetch(
            _sc_fetch("https://www.youtube.com/watch?v=biz12345678"),
            policy=pol,
            account_id=ACC,
            attribution=ATTR_A,
            provider_key="require:scrapecreators:bind-1",
            upstream=lambda: _upstream("https://www.youtube.com/watch?v=biz12345678"),
            now=NOW,
        )
        assert r_biz.cache is not None and r_biz.cache.origin is CacheOrigin.UPSTREAM
        assert r_biz.cache.estimated_savings_usd == Decimal("0.000994")

        svc.set_limits(_sc_limits(scrapecreators_price_profile("enterprise")))
        r_ent = await svc.cache_service.execute_fetch(
            _sc_fetch("https://www.youtube.com/watch?v=ent12345678"),
            policy=pol,
            account_id=ACC,
            attribution=ATTR_A,
            provider_key="require:scrapecreators:bind-1",
            upstream=lambda: _upstream("https://www.youtube.com/watch?v=ent12345678"),
            now=NOW,
        )
        assert r_ent.cache is not None and r_ent.cache.origin is CacheOrigin.UPSTREAM
        assert r_ent.cache.estimated_savings_usd is None
    finally:
        await svc.aclose()
        await repo.close()
