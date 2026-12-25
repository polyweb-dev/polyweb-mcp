"""Unit tests for ScrapeCreators endpoint inventory, strict options, and REST/MCP parity."""

from __future__ import annotations

import hashlib
import json
from typing import Any, cast

import pytest
from pydantic import ValidationError
from scripts.ci.check_release_compat import export_current_mcp_schemas, export_current_openapi

from polyweb.models.contracts import FetchRequest, SearchRequest
from polyweb.models.scrapecreators import (
    ALL_ROUTES,
    CACHEABLE_ROUTES,
    DEFERRED_ROUTES,
    FETCH_ROUTES,
    INTERNAL_ROUTES,
    PINNED_OPENAPI_OPERATIONS,
    POST_FALLBACK_ROUTES,
    ROUTE_BY_ID,
    ROUTE_BY_METHOD_PATH,
    SCRAPECREATORS_OPENAPI_DATE,
    SCRAPECREATORS_OPENAPI_OPERATION_COUNT,
    SCRAPECREATORS_OPENAPI_PATH_COUNT,
    SCRAPECREATORS_OPENAPI_SHA256,
    SCRAPECREATORS_OPENAPI_TAG_COUNT,
    SCRAPECREATORS_POST_FALLBACK_THRESHOLD_BYTES,
    SEARCH_ROUTES,
    ScrapeCreatorsFetchOptions,
    ScrapeCreatorsSearchOptions,
    estimate_paid_ai_transcript_credits,
    estimate_route_max_credits,
    resolve_fetch_route,
    resolve_search_route,
    should_use_post_fallback,
    verify_openapi_snapshot,
)
from polyweb.models.scrapecreators.descriptor import FamilyBuilder, PricingSpec
from polyweb.models.scrapecreators.inventory import _build_indexes
from polyweb.services.provider_options_catalog import describe_provider_options


def _synthetic_openapi_from_inventory() -> dict[str, Any]:
    """Build a synthetic OpenAPI document matching every pinned route descriptor."""
    paths: dict[str, dict[str, Any]] = {}
    for route in ALL_ROUTES:
        enum_by_wire: dict[str, list[str]] = {}
        for opt_name, values in route.enum_constraints:
            wire = route.wire_param_for(opt_name)
            if wire is not None:
                enum_by_wire[wire] = list(values)
        if route.freshness.supports_cache_max_age:
            enum_by_wire["cache_max_age"] = ["1d", "3d", "7d", "14d", "30d"]
        wire_names = sorted(route.all_openapi_wire_params)
        if route.method == "POST":
            props = {
                name: (
                    {"type": "string", "enum": enum_by_wire[name]}
                    if name in enum_by_wire
                    else {"type": "string"}
                )
                for name in wire_names
            }
            op: dict[str, Any] = {
                "requestBody": {"content": {"application/json": {"schema": {"properties": props}}}}
            }
        else:
            op = {
                "parameters": [
                    {
                        "name": name,
                        "in": "query",
                        "schema": (
                            {"type": "string", "enum": enum_by_wire[name]}
                            if name in enum_by_wire
                            else {"type": "string"}
                        ),
                    }
                    for name in wire_names
                ]
            }
        paths.setdefault(route.path, {})[route.method.lower()] = op
    return {"openapi": "3.1.0", "paths": paths}


def test_inventory_exhaustiveness_uniqueness_and_option_field_alignment() -> None:
    assert SCRAPECREATORS_OPENAPI_DATE == "2026-12-20"
    assert len(SCRAPECREATORS_OPENAPI_SHA256) == 64
    assert len(ALL_ROUTES) == SCRAPECREATORS_OPENAPI_OPERATION_COUNT == 214
    assert len(PINNED_OPENAPI_OPERATIONS) == 214
    assert len({r.path for r in ALL_ROUTES}) == SCRAPECREATORS_OPENAPI_PATH_COUNT == 211
    assert len({r.family for r in ALL_ROUTES}) == SCRAPECREATORS_OPENAPI_TAG_COUNT == 39
    assert sum(1 for r in ALL_ROUTES if r.primitive == "fetch") == 165
    assert sum(1 for r in ALL_ROUTES if r.primitive == "search") == 42
    assert len(FETCH_ROUTES) == 164
    assert len(SEARCH_ROUTES) == 40
    assert len(CACHEABLE_ROUTES) == 36
    assert len(INTERNAL_ROUTES) == 4
    assert len(DEFERRED_ROUTES) == 3
    assert set(POST_FALLBACK_ROUTES) == {
        "/v1/facebook/adLibrary/search/ads",
        "/v1/facebook/adLibrary/company/ads",
        "/v1/reddit/post/comments",
    }
    for route in (*INTERNAL_ROUTES, *DEFERRED_ROUTES):
        assert route.status_reason
        assert (route.platform, route.resource) not in SEARCH_ROUTES
        assert (route.platform, route.resource) not in FETCH_ROUTES
    assert {r.path for r in DEFERRED_ROUTES} == {
        "/v1/find-social-profiles",
        "/v1/find-creator-emails",
        "/v1/detect-age-gender",
    }

    search_model_opts = set(ScrapeCreatorsSearchOptions.model_fields) - {"platform", "resource"}
    search_table_opts = {opt for r in SEARCH_ROUTES.values() for opt in r.allowed_options}
    assert search_model_opts == search_table_opts

    fetch_model_opts = set(ScrapeCreatorsFetchOptions.model_fields) - {"platform", "resource"}
    fetch_table_opts = {opt for r in FETCH_ROUTES.values() for opt in r.allowed_options}
    assert fetch_model_opts == fetch_table_opts

    # Index builder rejects duplicate operations, route IDs, selectors, defaults, and hosts.
    g = FamilyBuilder("google", "google", ("example.invalid",))
    dup_a = g.search("search", "/v1/a", default=True)
    dup_b = g.search("search", "/v1/b", route_id="google.search.alt", default=True)
    dup_def = g.search("other", "/v1/b", default=True)
    with pytest.raises(ValueError, match="Duplicate ScrapeCreators operation"):
        _build_indexes((dup_a, dup_a))
    with pytest.raises(ValueError, match="Duplicate ScrapeCreators route_id"):
        _build_indexes((dup_a, g.search("other", "/v1/b", route_id=dup_a.route_id)))
    with pytest.raises(ValueError, match="Duplicate ScrapeCreators search selector"):
        _build_indexes((dup_a, dup_b))
    with pytest.raises(ValueError, match="Ambiguous default search resource"):
        _build_indexes((dup_a, dup_def))
    f_a = g.fetch("item", "/v1/f1")
    with pytest.raises(ValueError, match="Duplicate ScrapeCreators fetch selector"):
        _build_indexes((f_a, g.fetch("item", "/v1/f2", route_id="google.item2")))
    other_fam = FamilyBuilder("other", "other", ("example.invalid",))
    with pytest.raises(ValueError, match="Ambiguous host"):
        _build_indexes((f_a, other_fam.fetch("item", "/v1/f2")))


def test_openapi_drift_verifier_detects_all_drift_modes() -> None:
    doc = _synthetic_openapi_from_inventory()
    assert verify_openapi_snapshot(doc) == ()

    # SHA-256 mismatch
    sha_findings = verify_openapi_snapshot(doc, raw_bytes=b"{}")
    assert any("SHA-256 drift" in item for item in sha_findings)

    # Missing paths object
    assert verify_openapi_snapshot({"openapi": "3.1.0"}) == (
        "OpenAPI document is missing a valid 'paths' object",
    )

    # Added op, removed op, extra param, missing param, cache mismatch, enum drift, new enum
    drifted = json.loads(json.dumps(doc))
    drifted["paths"]["/v1/unreviewed/new"] = {"get": {"parameters": []}}
    del drifted["paths"]["/v1/linkme"]
    drifted["paths"]["/v1/google/search"]["get"]["parameters"].append(
        {"name": "surprise", "in": "query", "schema": {"type": "string", "enum": ["a"]}}
    )
    drifted["paths"]["/v1/twitter/profile"]["get"]["parameters"] = [
        p
        for p in drifted["paths"]["/v1/twitter/profile"]["get"]["parameters"]
        if p["name"] != "cache_max_age"
    ]
    for param in drifted["paths"]["/v1/linkedin/search/jobs"]["get"]["parameters"]:
        if param["name"] == "date_posted":
            param["schema"]["enum"] = ["last-24-hours"]
    for param in drifted["paths"]["/v1/instagram/profile"]["get"]["parameters"]:
        if param["name"] == "cache_max_age":
            param["schema"]["enum"] = ["1d", "999d"]
    for param in drifted["paths"]["/v1/google/search"]["get"]["parameters"]:
        if param["name"] == "region":
            param["required"] = True
    findings = verify_openapi_snapshot(drifted)
    assert any("Unreviewed OpenAPI operation added: GET /v1/unreviewed/new" in f for f in findings)
    assert any("Pinned OpenAPI operation removed: GET /v1/linkme" in f for f in findings)
    assert any("unreviewed params ['surprise']" in f for f in findings)
    assert any("unreviewed enum params ['surprise']" in f for f in findings)
    assert any("cache_max_age mismatch" in f for f in findings)
    assert any("param 'cache_max_age': enum drift" in f for f in findings)
    assert any("OpenAPI newly required params ['region']" in f for f in findings)
    assert any("enum drift" in f for f in findings)
    assert hashlib.sha256(b"x").hexdigest() != SCRAPECREATORS_OPENAPI_SHA256


@pytest.mark.parametrize(
    ("payload", "expected_route_id"),
    [
        ({}, "google.search.search"),
        (
            {"platform": "google", "date_posted": "last-month", "cursor": "2"},
            "google.search.search",
        ),
        ({"platform": "google", "page": 11, "region": "US"}, "google.search.search"),
        (
            {"platform": "linkedin", "resource": "jobs", "date_posted": "last-week"},
            "linkedin.search.jobs",
        ),
        ({"platform": "linkedin", "resource": "posts", "cursor": "11"}, "linkedin.search.posts"),
        (
            {
                "platform": "linkedin",
                "resource": "ads",
                "countries": "US",
                "start_date": "2026-01-01",
                "end_date": "2026-01-31",
            },
            "linkedin.search.ads",
        ),
        (
            {
                "platform": "instagram",
                "resource": "reels",
                "start_date": "2026-01-01",
                "end_date": "2026-01-31",
            },
            "instagram.search.reels",
        ),
        (
            {
                "platform": "tiktok",
                "resource": "ad_library",
                "region": "DE,FR",
                "advertiser_name": "Acme",
                "adv_biz_ids": "123",
                "ages": "18-24,25-34",
                "ad_reach": "0-10k,100k+",
            },
            "tiktok.ad_library.search",
        ),
        (
            {
                "platform": "tiktok",
                "resource": "ad_library",
                "region": "all",
                "start_time": 100,
                "end_time": 200,
                "keyword_only": True,
            },
            "tiktok.ad_library.search",
        ),
        (
            {
                "platform": "facebook",
                "resource": "marketplace",
                "lat": 37.7,
                "lng": -122.4,
                "min_price": 10,
                "max_price": 50,
            },
            "facebook.search.marketplace",
        ),
        (
            {"platform": "facebook", "resource": "ad_company_ads", "page_id": "123"},
            "facebook.search.ad_company_ads",
        ),
        (
            {
                "platform": "google",
                "resource": "company_ads",
                "domain": "example.com",
                "topic": "political",
                "region": "US",
                "get_ad_details": True,
            },
            "google.search.company_ads",
        ),
        ({"platform": "apple_music", "result_type": "song"}, "apple_music.search.search"),
        (
            {"platform": "youtube", "resource": "channel", "handle": "acme"},
            "youtube.search.channel",
        ),
        (
            {"platform": "reddit", "resource": "subreddit", "subreddit": "python"},
            "reddit.search.subreddit",
        ),
    ],
)
def test_search_options_valid_cases(payload: dict[str, Any], expected_route_id: str) -> None:
    req = SearchRequest.model_validate(
        {"query": "infrastructure", "providerOptions": {"scrapecreators": payload}}
    )
    assert req.provider_options is not None and req.provider_options.scrapecreators is not None
    assert resolve_search_route(req.provider_options.scrapecreators).route_id == expected_route_id
    assert resolve_search_route(None).route_id == "google.search.search"


@pytest.mark.parametrize(
    ("payload", "match"),
    [
        ({"unknown_flag": True}, r"extra_forbidden|Extra inputs"),
        ({"platform": "google", "cache_max_age": "7d"}, r"extra_forbidden|Extra inputs"),
        ({"platform": "linkedin"}, r"explicit search resource"),
        ({"platform": "facebook"}, r"explicit search resource"),
        ({"platform": "google", "resource": "jobs"}, r"not supported"),
        ({"platform": "google", "page": 12}, r"page must be <= 11"),
        ({"platform": "google", "cursor": "12"}, r"cursor must be <= 11"),
        ({"platform": "google", "cursor": "0"}, r"cursor must be >= 1"),
        ({"platform": "google", "cursor": "abc"}, r"integer"),
        ({"platform": "google", "cursor": "²"}, r"integer"),
        ({"platform": "google", "cursor": "2", "page": 2}, r"cannot both"),
        (
            {"platform": "linkedin", "resource": "jobs", "date_posted": "last-month"},
            r"invalid value",
        ),
        ({"platform": "linkedin", "resource": "jobs", "cursor": "991"}, r"cursor must be <= 990"),
        ({"platform": "facebook", "resource": "marketplace"}, r"requires option\(s\): lat, lng"),
        (
            {
                "platform": "facebook",
                "resource": "marketplace",
                "lat": 1.0,
                "lng": 2.0,
                "min_price": 50,
                "max_price": 10,
            },
            r"min_price",
        ),
        (
            {"platform": "facebook", "resource": "ad_company_ads"},
            r"requires at least one of: page_id, company_name",
        ),
        (
            {"platform": "google", "resource": "company_ads"},
            r"requires at least one of: domain, advertiser_id",
        ),
        ({"platform": "youtube", "resource": "channel"}, r"requires option\(s\): handle"),
        ({"platform": "reddit", "resource": "subreddit"}, r"requires option\(s\): subreddit"),
        (
            {"platform": "tiktok", "resource": "ad_library", "adv_biz_ids": "123"},
            r"requires 'advertiser_name'",
        ),
        (
            {"platform": "tiktok", "resource": "ad_library", "region": "US"},
            r"invalid value for 'region'",
        ),
        (
            {"platform": "tiktok", "resource": "ad_library", "start_time": 100},
            r"must be provided together",
        ),
        (
            {"platform": "tiktok", "resource": "ad_library", "start_time": 0, "end_time": 100},
            r"greater than or equal to 1",
        ),
        (
            {
                "platform": "tiktok",
                "resource": "ad_library",
                "start_time": 100,
                "end_time": 9_007_199_254_740_992,
            },
            r"less than or equal to",
        ),
        (
            {"platform": "tiktok", "resource": "ad_library", "ages": "18-24,18-24"},
            r"invalid value for 'ages'",
        ),
        (
            {"platform": "tiktok", "resource": "ad_library", "ages": "all,18-24"},
            r"invalid value for 'ages'",
        ),
        (
            {"platform": "tiktok", "resource": "ad_library", "ad_reach": "10k-100k,10K-100K"},
            r"invalid value for 'ad_reach'",
        ),
        (
            {
                "platform": "tiktok",
                "resource": "ad_library",
                "keyword_only": True,
                "advertiser_name": "Acme",
            },
            r"cannot be combined",
        ),
        (
            {"platform": "instagram", "resource": "reels", "start_date": "2026-01-01"},
            r"must be provided together",
        ),
        (
            {
                "platform": "instagram",
                "resource": "reels",
                "date_posted": "last-week",
                "start_date": "2026-01-01",
                "end_date": "2026-01-31",
            },
            r"cannot be combined",
        ),
        (
            {"platform": "linkedin", "resource": "ads", "start_date": "2026-01-01"},
            r"must be provided together",
        ),
        (
            {
                "platform": "google",
                "resource": "company_ads",
                "domain": "example.com",
                "topic": "political",
            },
            r"requires 'region'",
        ),
        (
            {"platform": "apple_music", "result_type": "SECRET_SENTINEL_VAL"},
            r"invalid value for 'result_type'",
        ),
        (
            {"platform": "tiktok", "resource": "ad_library", "start_time": 200, "end_time": 100},
            r"start_time",
        ),
        ({"platform": "google", "include_extras": True}, r"not supported by route"),
    ],
)
def test_search_options_rejects_invalid_and_ambiguous_inputs(
    payload: dict[str, Any], match: str
) -> None:
    with pytest.raises(ValidationError, match=match) as exc_info:
        SearchRequest.model_validate(
            {"query": "test", "providerOptions": {"scrapecreators": payload}}
        )
    assert all("SECRET_SENTINEL_VAL" not in err["msg"] for err in exc_info.value.errors())
    if payload.get("result_type") == "SECRET_SENTINEL_VAL":
        with pytest.raises(ValidationError, match=match) as sc_exc:
            ScrapeCreatorsSearchOptions.model_validate(payload)
        assert "SECRET_SENTINEL_VAL" not in str(sc_exc.value)


@pytest.mark.parametrize(
    ("url", "opts", "expected_route_id"),
    [
        ("https://x.com/example", {"resource": "profile"}, "twitter.profile"),
        ("https://x.com/example", {}, "twitter.profile"),
        ("https://twitter.com/example/status/123", {}, "twitter.post"),
        ("https://x.com/i/communities/123", {}, "twitter.community"),
        (
            "https://www.instagram.com/p/EXAMPLE/",
            {"resource": "comments", "include_replies": True},
            "instagram.comments",
        ),
        (
            "https://www.instagram.com/p/EXAMPLE/",
            {"resource": "comment_replies", "comment_id": "c1"},
            "instagram.comment_replies",
        ),
        (
            "https://www.instagram.com/acme/",
            {"resource": "basic_profile", "user_id": "42", "cache_max_age": "7d"},
            "instagram.basic_profile",
        ),
        ("https://www.instagram.com/acme/p/EXAMPLE/", {}, "instagram.post"),
        ("https://www.instagram.com/acme/reel/EXAMPLE/", {}, "instagram.post"),
        ("https://www.instagram.com/reels/", {}, "instagram.trending"),
        ("https://www.instagram.com/reels/audio/123/", {}, "instagram.audio_reels"),
        ("https://www.instagram.com/stories/highlights/123/", {}, "instagram.highlight_detail"),
        ("https://www.tiktok.com/@acme", {}, "tiktok.profile"),
        ("https://www.tiktok.com/@acme/video/123", {"download_media": True}, "tiktok.video"),
        ("https://www.tiktok.com/@acme/live", {}, "tiktok.user_live"),
        ("https://www.tiktok.com/@acme/collection/favs", {}, "tiktok.collection_videos"),
        ("https://www.tiktok.com/music/Track-123", {}, "tiktok.song"),
        ("https://www.tiktok.com/explore", {"region": "US"}, "tiktok.trending"),
        ("https://shop.tiktok.com/shop/pdp/item/123", {}, "tiktok.product"),
        ("https://shop.tiktok.com/shop/store/acme", {}, "tiktok.shop_products"),
        ("https://library.tiktok.com/ads/detail/?ad_id=123", {}, "tiktok.ad"),
        ("https://vm.tiktok.com/ZM123/", {}, "tiktok.video"),
        ("https://www.youtube.com/watch?v=abc", {}, "youtube.video"),
        ("https://youtu.be/abc", {}, "youtube.video"),
        ("https://www.youtube.com/live/abc", {}, "youtube.video"),
        ("https://www.youtube.com/@acme", {}, "youtube.channel"),
        ("https://www.youtube.com/shorts", {}, "youtube.trending"),
        ("https://www.youtube.com/playlist?list=PL1", {}, "youtube.playlist"),
        ("https://www.youtube.com/post/Ugkx1", {}, "youtube.community_post"),
        (
            "https://www.youtube.com/watch?v=abc",
            {"resource": "comment_replies", "cursor": "tok1"},
            "youtube.comment_replies",
        ),
        (
            "https://www.linkedin.com/company/acme",
            {"resource": "company_posts", "page": 7},
            "linkedin.company_posts",
        ),
        ("https://www.facebook.com/acme", {}, "facebook.profile"),
        ("https://fb.watch/abc/", {}, "facebook.post"),
        ("https://www.facebook.com/groups/123", {}, "facebook.group"),
        ("https://www.facebook.com/answers/topic", {}, "facebook.answers"),
        ("https://www.facebook.com/marketplace/item/123", {}, "facebook.marketplace_item"),
        ("https://www.facebook.com/events/explore/miami/123", {}, "facebook.events"),
        ("https://www.facebook.com/events/123", {}, "facebook.event_details"),
        ("https://www.facebook.com/ads/library/?id=123", {}, "facebook.ad"),
        (
            "https://www.facebook.com/acme/posts/123",
            {"resource": "comment_replies", "feedback_id": "f1", "expansion_token": "e1"},
            "facebook.comment_replies",
        ),
        (
            "https://www.facebook.com/acme/posts/123",
            {"allow_long_transcription": False},
            "facebook.post",
        ),
        ("https://www.linkedin.com/in/alice", {}, "linkedin.profile"),
        ("https://www.linkedin.com/company/acme", {}, "linkedin.company"),
        ("https://www.linkedin.com/posts/acme_123", {}, "linkedin.post"),
        ("https://www.linkedin.com/jobs/view/123", {}, "linkedin.job"),
        ("https://www.linkedin.com/ad-library/detail/123", {}, "linkedin.ad"),
        ("https://github.com/octocat", {}, "github.profile"),
        ("https://github.com/octocat/hello-world", {}, "github.repository"),
        ("https://github.com/trending", {}, "github.trending_repositories"),
        ("https://github.com/trending/developers", {}, "github.trending_developers"),
        ("https://adstransparency.google.com/advertiser/AR1/creative/CR1", {}, "google.ad"),
        ("https://www.reddit.com/user/alice", {}, "reddit.profile"),
        ("https://www.reddit.com/r/python", {}, "reddit.subreddit"),
        ("https://www.reddit.com/r/python/comments/abc/title/", {}, "reddit.post"),
        ("https://redd.it/abc", {}, "reddit.post"),
        ("https://truthsocial.com/@alice", {}, "truthsocial.profile"),
        ("https://truthsocial.com/@alice/posts/123", {}, "truthsocial.post"),
        ("https://www.threads.net/@alice", {}, "threads.profile"),
        ("https://www.threads.net/@alice/post/123", {}, "threads.post"),
        ("https://bsky.app/profile/alice.bsky.social", {}, "bluesky.profile"),
        ("https://bsky.app/profile/alice.bsky.social/post/123", {}, "bluesky.post"),
        ("https://www.pinterest.com/pin/123/", {}, "pinterest.pin"),
        ("https://pin.it/abc", {}, "pinterest.pin"),
        ("https://www.pinterest.com/ideas/design/123/", {}, "pinterest.topic"),
        ("https://www.pinterest.com/alice/", {}, "pinterest.profile"),
        ("https://www.pinterest.com/alice/boards-name/", {}, "pinterest.board"),
        ("https://www.twitch.tv/acme", {}, "twitch.profile"),
        ("https://clips.twitch.tv/ClipSlug", {}, "twitch.clip"),
        ("https://kick.com/acme", {}, "kick.follower_count"),
        ("https://kick.com/acme/videos/123", {}, "kick.video"),
        ("https://kick.com/acme/clips/123", {}, "kick.clip"),
        ("https://music.apple.com/us/artist/acme/1", {}, "apple_music.artist"),
        ("https://music.apple.com/us/album/rec/1", {}, "apple_music.album"),
        ("https://music.apple.com/us/song/hit/1", {}, "apple_music.track"),
        ("https://open.spotify.com/user/alice", {}, "spotify.profile"),
        ("https://open.spotify.com/artist/1", {}, "spotify.artist"),
        ("https://open.spotify.com/track/1", {}, "spotify.track"),
        ("https://open.spotify.com/album/1", {}, "spotify.album"),
        ("https://open.spotify.com/playlist/1", {}, "spotify.playlist"),
        ("https://open.spotify.com/show/1", {}, "spotify.podcast"),
        ("https://soundcloud.com/acme", {}, "soundcloud.artist"),
        ("https://soundcloud.com/acme/track-1", {}, "soundcloud.track"),
        ("https://www.kwai.com/@acme", {}, "kwai.profile"),
        ("https://www.kwai.com/@acme/video/1", {}, "kwai.post"),
        ("https://www.flickr.com/people/alice", {}, "flickr.profile"),
        ("https://www.flickr.com/photos/alice", {}, "flickr.profile"),
        ("https://www.flickr.com/photos/alice/123", {}, "flickr.post"),
        ("https://flic.kr/p/2pAbCdE", {}, "flickr.post"),
        ("https://www.snapchat.com/add/alice", {}, "snapchat.profile"),
        ("https://www.snapchat.com/@alice", {}, "snapchat.profile"),
        ("https://story.snapchat.com/s/alice", {}, "snapchat.profile"),
        ("https://www.snapchat.com/spotlight/123", {}, "snapchat.spotlight"),
        ("https://t.snapchat.com/abc123", {}, "snapchat.spotlight"),
        ("https://t.me/channelname", {}, "telegram.channel"),
        ("https://t.me/s/channelname", {}, "telegram.channel"),
        ("https://t.me/channelname/42", {}, "telegram.post"),
        ("https://t.me/s/channelname/42", {}, "telegram.post"),
        ("https://www.cosmos.so/alice", {}, "cosmos.profile"),
        ("https://www.cosmos.so/e/123", {}, "cosmos.post"),
        ("https://www.cosmos.so/alice/design", {}, "cosmos.cluster"),
        ("https://rumble.com/c/acme", {}, "rumble.videos"),
        ("https://rumble.com/v123-demo.html", {}, "rumble.video"),
        ("https://www.amazon.com/shop/acme", {}, "amazon.shop"),
        ("https://linktr.ee/acme", {}, "linktree.link_in_bio"),
        ("https://komi.io/acme", {}, "komi.link_in_bio"),
        ("https://pillar.io/acme", {}, "pillar.link_in_bio"),
        ("https://lnk.bio/acme", {}, "linkbio.link_in_bio"),
        ("https://link.me/acme", {}, "linkme.link_in_bio"),
    ],
)
def test_fetch_route_resolution_covers_all_30_platforms(
    url: str, opts: dict[str, Any], expected_route_id: str
) -> None:
    req = FetchRequest.model_validate({"url": url, "providerOptions": {"scrapecreators": opts}})
    assert req.provider_options is not None and req.provider_options.scrapecreators is not None
    assert (
        resolve_fetch_route(str(req.url), req.provider_options.scrapecreators).route_id
        == expected_route_id
    )
    if not opts:
        assert resolve_fetch_route(url, None).route_id == expected_route_id


@pytest.mark.parametrize(
    ("url", "opts", "match"),
    [
        ("https://x.com/example", {"extra_field": 1}, r"extra_forbidden|Extra inputs"),
        ("http://x.com/example", {}, r"HTTPS"),
        ("https://user:pass@x.com/example", {}, r"credentials"),
        ("https://@x.com/alice", {}, r"credentials|'@'"),
        ("https://x.com:8443/example", {}, r"non-standard ports"),
        ("https://x.com/a%2fb", {}, r"encoded separators"),
        ("https://www.instagram.com/p\\ABC/", {}, r"backslashes"),
        ("https://x.com/a/../alice", {}, r"dot path segments"),
        ("https://x.com/%2e%2e/b", {}, r"encoded separators or dots"),
        ("https://www.instagram.com/p/ABC%252fDEF/", {}, r"encoded separators"),
        ("https://x.com.evil.example/a", {}, r"documented ScrapeCreators Fetch host"),
        ("https://example.com/article", {}, r"documented ScrapeCreators Fetch host"),
        ("https://x.com/example", {"platform": "instagram"}, r"conflicts with URL platform"),
        ("https://x.com/example", {"resource": "comments"}, r"not supported"),
        ("https://www.instagram.com/", {}, r"cannot infer default"),
        ("https://www.instagram.com/", {"resource": "post"}, r"missing required target anchor"),
        (
            "https://www.instagram.com/?foo=bar",
            {"resource": "comments"},
            r"missing required target anchor",
        ),
        ("https://x.com/", {"resource": "profile"}, r"missing required target anchor"),
        (
            "https://library.tiktok.com/ads/detail/?ad_id=1",
            {"resource": "profile"},
            r"is not supported by route 'tiktok.profile'",
        ),
        ("https://www.amazon.com/dp/B0123", {}, r"cannot infer default"),
        (
            "https://www.amazon.com/dp/B0123",
            {"resource": "shop"},
            r"does not match canonical target",
        ),
        ("https://adstransparency.google.com/foo", {}, r"cannot infer default"),
        (
            "https://adstransparency.google.com/foo",
            {"resource": "ad"},
            r"does not match canonical target",
        ),
        ("https://library.tiktok.com/", {}, r"cannot infer default"),
        ("https://library.tiktok.com/", {"resource": "ad"}, r"missing required target anchor"),
        ("https://www.twitch.tv/videos/12345", {}, r"cannot infer default"),
        (
            "https://www.twitch.tv/videos/12345",
            {"resource": "profile"},
            r"does not match canonical target",
        ),
        (
            "https://flic.kr/p/2pAbCdE",
            {"resource": "profile"},
            r"is not supported by route 'flickr.profile'",
        ),
        (
            "https://www.linkedin.com/company/acme",
            {"resource": "company_posts", "page": 8},
            r"page must be <= 7",
        ),
        ("https://github.com/octocat", {"cache_max_age": "7d"}, r"not supported by route"),
        (
            "https://www.youtube.com/watch?v=abc",
            {"resource": "comments", "include_replies": True},
            r"not supported",
        ),
        (
            "https://www.instagram.com/p/ABC/",
            {"resource": "transcript", "allow_long_transcription": True},
            r"allow_long_transcription=true is disabled",
        ),
        (
            "https://www.instagram.com/p/ABC/",
            {"resource": "comment_replies"},
            r"requires option\(s\): comment_id",
        ),
        (
            "https://www.youtube.com/watch?v=abc",
            {"resource": "comment_replies"},
            r"requires an explicit 'cursor'",
        ),
        (
            "https://www.facebook.com/a/posts/1",
            {"resource": "comment_replies", "feedback_id": "f1"},
            r"expansion_token",
        ),
        (
            "https://www.tiktok.com/explore",
            {"resource": "trending"},
            r"requires option\(s\): region",
        ),
        ("https://www.tiktok.com/live", {"resource": "live", "room_id": "1"}, r"user_id"),
        (
            "https://www.tiktok.com/@a/video/1",
            {"resource": "comments", "cursor": "1", "page": 1},
            r"cannot both",
        ),
        ("https://www.instagram.com/acme/", {"resource": "basic_profile"}, r"user_id"),
    ],
)
def test_fetch_options_rejects_bad_urls_anchors_and_flags(
    url: str, opts: dict[str, Any], match: str
) -> None:
    with pytest.raises(ValidationError, match=match):
        FetchRequest.model_validate({"url": url, "providerOptions": {"scrapecreators": opts}})


def test_standalone_fetch_options_rejects_impossible_combinations() -> None:
    with pytest.raises(ValidationError, match="not supported"):
        ScrapeCreatorsFetchOptions(platform="twitter", resource="comments")
    with pytest.raises(ValidationError, match="allow_long_transcription=true is disabled"):
        ScrapeCreatorsFetchOptions(allow_long_transcription=True)
    with pytest.raises(ValidationError, match="cannot both"):
        ScrapeCreatorsFetchOptions(cursor="1", page=1)
    with pytest.raises(ValidationError, match="not supported"):
        ScrapeCreatorsFetchOptions(resource="profile", include_replies=True)
    assert ScrapeCreatorsFetchOptions(
        platform="instagram", resource="comments", include_replies=True
    )


def test_pricing_ceilings_paid_ai_formula_and_post_fallback_threshold() -> None:
    assert estimate_paid_ai_transcript_credits(60) == 10
    assert estimate_paid_ai_transcript_credits(177) == 30
    assert estimate_paid_ai_transcript_credits(1) == 10
    for bad in (0, -1, True):
        with pytest.raises(ValueError):
            estimate_paid_ai_transcript_credits(cast(Any, bad))

    assert estimate_route_max_credits(ROUTE_BY_ID["account.credit_balance"]) == 0
    assert estimate_route_max_credits(ROUTE_BY_ID["google.search.search"]) == 1
    assert estimate_route_max_credits(ROUTE_BY_ID["tiktok.audience"]) == 26
    assert estimate_route_max_credits(ROUTE_BY_ID["instagram.post"], {"download_media": True}) == 10
    assert (
        estimate_route_max_credits(ROUTE_BY_ID["instagram.comments"], {"include_replies": True})
        == 15
    )
    assert (
        estimate_route_max_credits(
            ROUTE_BY_ID["google.search.company_ads"], {"get_ad_details": True}
        )
        == 25
    )
    with pytest.raises(ValueError, match="deferred"):
        estimate_route_max_credits(ROUTE_BY_ID["creator_tools.find_social_profiles"])
    with pytest.raises(ValueError, match="allow_long_transcription=true"):
        estimate_route_max_credits(
            ROUTE_BY_ID["instagram.transcript"], {"allow_long_transcription": True}
        )

    # POST overflow allowed ONLY on the 3 documented routes above 8 KiB.
    threshold = SCRAPECREATORS_POST_FALLBACK_THRESHOLD_BYTES
    for route in ALL_ROUTES:
        allowed = route.method == "GET" and route.path in POST_FALLBACK_ROUTES
        assert should_use_post_fallback(route, threshold) is False
        assert should_use_post_fallback(route, threshold + 1) is allowed
    assert PricingSpec(1).base_credits == 1
    assert ROUTE_BY_METHOD_PATH[("POST", "/v1/reddit/post/comments")].is_post_fallback is True
    # Transcript routes charge 0 on empty/no-transcript responses per OpenAPI.
    for rid in (
        "facebook.transcript",
        "facebook.ad_transcript",
        "instagram.transcript",
        "youtube.transcript",
    ):
        assert ROUTE_BY_ID[rid].pricing.empty_free is True
    # Direct wire_param_for checks (renamed wire param, cache_max_age, cursor/page, absent).
    rd_sub = ROUTE_BY_ID["reddit.subreddit"]
    assert rd_sub.wire_param_for("sort_by") == "sort"
    assert rd_sub.wire_param_for("cache_max_age") == "cache_max_age"
    assert rd_sub.wire_param_for("cursor") == "after"
    assert rd_sub.wire_param_for("nonexistent") is None
    assert ROUTE_BY_ID["google.search.search"].wire_param_for("page") == "page"
    # ZDR is rejected fail-closed with ScrapeCreators, while existing providers stay unaffected.
    with pytest.raises(ValidationError, match="zero_data_retention"):
        FetchRequest.model_validate(
            {
                "url": "https://x.com/example",
                "zero_data_retention": True,
                "providerOptions": {
                    "scrapecreators": {"resource": "profile", "cache_max_age": "7d"}
                },
            }
        )
    assert (
        FetchRequest(url="https://example.com/a", zero_data_retention=True).zero_data_retention
        is True
    )


def test_rest_and_mcp_schema_parity_compactness_and_existing_provider_invariance() -> None:
    openapi = export_current_openapi()
    mcp_tools = export_current_mcp_schemas()
    schemas = openapi["components"]["schemas"]

    # Compact schema guard: only 2 new option models, no 200-class union explosion.
    assert "ScrapeCreatorsSearchOptions" in schemas
    assert "ScrapeCreatorsFetchOptions" in schemas
    sc_schema_names = [name for name in schemas if "ScrapeCreators" in name]
    assert sc_schema_names == ["ScrapeCreatorsFetchOptions", "ScrapeCreatorsSearchOptions"]

    # MCP advertises compact options and exposes full strict fields via discovery.
    for tool_name, rest_opt_schema in (
        ("search", schemas["ScrapeCreatorsSearchOptions"]),
        ("fetch", schemas["ScrapeCreatorsFetchOptions"]),
    ):
        mcp_schema = mcp_tools[tool_name]
        assert "$ref" not in json.dumps(mcp_schema)
        mcp_po = mcp_schema["properties"]["request"]["properties"]["providerOptions"]
        assert mcp_po["type"] == "object"
        assert "properties" not in mcp_po
        assert "scrapecreators" in mcp_po["description"]
        assert "describe_provider_options" in mcp_po["description"]
        mcp_sc = describe_provider_options(tool_name, provider="scrapecreators", surface="mcp")[
            "schema"
        ]
        assert mcp_sc["additionalProperties"] is False
        assert rest_opt_schema["additionalProperties"] is False
        assert set(mcp_sc["properties"]) == set(rest_opt_schema["properties"])
        assert len(json.dumps(mcp_schema)) < 60_000

    # Serialized existing-provider requests stay byte-identical (no stray scrapecreators=None).
    existing_search = SearchRequest.model_validate(
        {"query": "polyweb", "providerOptions": {"tavily": {"search_depth": "fast"}}}
    )
    existing_fetch = FetchRequest.model_validate(
        {"url": "https://example.com/a", "providerOptions": {"serper": {"include_markdown": False}}}
    )
    for req in (
        SearchRequest(query="q"),
        existing_search,
        FetchRequest(url="https://example.com"),
        existing_fetch,
    ):
        dumped = req.model_dump(mode="json", by_alias=True)
        raw_json = req.model_dump_json()
        assert "scrapecreators" not in raw_json
        if dumped["providerOptions"] is not None:
            assert "scrapecreators" not in dumped["providerOptions"]
