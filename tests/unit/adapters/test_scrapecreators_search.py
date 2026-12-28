"""Unit tests for ScrapeCreators Search discovery dispatch, pagination, and normalization."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from polyweb.adapters._scrapecreators_search_dispatch import (
    build_scrapecreators_search_request,
    verify_search_continuation_binding,
)
from polyweb.adapters._scrapecreators_search_normalize import (
    build_scrapecreators_search_response,
    normalize_scrapecreators_search_response,
)
from polyweb.adapters._scrapecreators_support import (
    MAX_METADATA_BYTES,
    SCRAPECREATORS_BASE_URL,
    ScrapeCreatorsNotFoundError,
    ScrapeCreatorsPayloadError,
    clean_public_text,
    extract_next_cursor,
)
from polyweb.adapters.registry import adapter_factory
from polyweb.adapters.scrapecreators import ScrapeCreatorsAdapter
from polyweb.configuration.provider_config import get_provider_configs
from polyweb.models.contracts import SearchRequest
from polyweb.models.provider_names import ProviderName
from polyweb.models.scrapecreators import (
    POST_FALLBACK_ROUTES,
    ROUTE_BY_ID,
    SCRAPECREATORS_POST_FALLBACK_THRESHOLD_BYTES,
    SEARCH_ROUTES,
)
from polyweb.services.search_size_caps import cap_search_response

FIXED_NOW = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)


def _req(
    query: str = "developer infrastructure",
    opts: dict[str, Any] | None = None,
    **extra: Any,
) -> SearchRequest:
    data: dict[str, Any] = {"query": query, **extra}
    if opts is not None:
        data["providerOptions"] = {"scrapecreators": opts}
    return SearchRequest.model_validate(data)


def test_default_explicit_pin_maps_to_google_and_enforces_pages_1_to_11() -> None:
    # Default pin (providerOptions omitted) maps to Google SERP with country_code -> region
    wire_p1 = build_scrapecreators_search_request(_req("mcp servers", country_code="us"))
    assert wire_p1.method == "GET"
    assert wire_p1.descriptor.route_id == "google.search.search"
    assert wire_p1.url == f"{SCRAPECREATORS_BASE_URL}/v1/google/search"
    assert dict(wire_p1.query_params) == {"query": "mcp servers", "region": "US"}
    assert wire_p1.json_body is None
    assert wire_p1.max_credits == 1
    assert wire_p1.continuation_binding is not None

    # Explicit region overrides top-level country_code, date_posted + page=11 succeed
    wire_p11 = build_scrapecreators_search_request(
        _req(
            "mcp servers",
            {"platform": "google", "region": "GB", "date_posted": "last-month", "page": 11},
            country_code="US",
        )
    )
    assert dict(wire_p11.query_params) == {
        "query": "mcp servers",
        "page": "11",
        "region": "GB",
        "date_posted": "last-month",
    }

    # Cursor string "2" maps to wire param "page" and matches page=1 binding for same filters
    wire_p2_cur = build_scrapecreators_search_request(
        _req("mcp servers", {"platform": "google", "cursor": "2"}, country_code="US")
    )
    assert dict(wire_p2_cur.query_params) == {
        "query": "mcp servers",
        "page": "2",
        "region": "US",
    }
    assert wire_p2_cur.continuation_binding == wire_p1.continuation_binding
    assert verify_search_continuation_binding(
        _req("mcp servers", {"platform": "google", "cursor": "11"}, country_code="US"),
        wire_p1.continuation_binding,
    )
    assert not verify_search_continuation_binding(
        _req("mcp servers", {"platform": "google", "cursor": "2"}, country_code="GB"),
        wire_p1.continuation_binding,
    )
    assert not verify_search_continuation_binding(_req("mcp servers", {"platform": "google"}), "")

    # Page 12 fails closed locally via page or cursor
    for bad in ({"page": 12}, {"cursor": "12"}, {"cursor": "0"}):
        with pytest.raises(ValidationError):
            _req("mcp servers", {"platform": "google", **bad})


@pytest.mark.parametrize(
    ("route_id", "query", "opts", "extra", "exp_path", "exp_params", "exp_credits"),
    [
        (
            "google.search.search",
            "polyweb",
            {"platform": "google", "date_posted": "last-week", "cursor": "3"},
            {"country_code": "CA"},
            "/v1/google/search",
            {"query": "polyweb", "page": "3", "region": "CA", "date_posted": "last-week"},
            1,
        ),
        (
            "google.search.company_ads",
            "ignored-query",
            {
                "platform": "google",
                "resource": "company_ads",
                "domain": "acme.com",
                "topic": "political",
                "region": "US",
                "ad_platform": "youtube",
                "format": "video",
                "get_ad_details": True,
                "cursor": "CgoAP7z%2F%3D",
            },
            {},
            "/v1/google/company/ads",
            {
                "cursor": "CgoAP7z%2F%3D",
                "region": "US",
                "domain": "acme.com",
                "format": "video",
                "topic": "political",
                "platform": "youtube",
                "get_ad_details": "true",
            },
            25,
        ),
        (
            "google.search.ad_advertisers",
            "acme",
            {"platform": "google", "resource": "ad_advertisers"},
            {"country_code": "DE"},
            "/v1/google/adLibrary/advertisers/search",
            {"query": "acme", "region": "DE"},
            1,
        ),
        (
            "linkedin.search.jobs",
            "platform engineer",
            {
                "platform": "linkedin",
                "resource": "jobs",
                "location": "Remote",
                "date_posted": "last-24-hours",
                "company_id": "1234",
                "cursor": "10",
            },
            {},
            "/v1/linkedin/search/jobs",
            {
                "query": "platform engineer",
                "cursor": "10",
                "date_posted": "last-24-hours",
                "location": "Remote",
                "company_id": "1234",
            },
            1,
        ),
        (
            "linkedin.search.posts",
            "mcp",
            {
                "platform": "linkedin",
                "resource": "posts",
                "date_posted": "last-week",
                "cursor": "2",
            },
            {},
            "/v1/linkedin/search/posts",
            {"query": "mcp", "cursor": "2", "date_posted": "last-week"},
            1,
        ),
        (
            "linkedin.search.ads",
            "cloud",
            {
                "platform": "linkedin",
                "resource": "ads",
                "company": "Acme",
                "start_date": "2026-01-01",
                "end_date": "2026-01-31",
                "cursor": "tok_li_1",
            },
            {"country_code": "US"},
            "/v1/linkedin/ads/search",
            {
                "keyword": "cloud",
                "cursor": "tok_li_1",
                "countries": "US",
                "startDate": "2026-01-01",
                "endDate": "2026-01-31",
                "company": "Acme",
            },
            1,
        ),
        (
            "reddit.search.search",
            "fastapi",
            {
                "platform": "reddit",
                "filter": "posts",
                "sort_by": "top",
                "timeframe": "month",
                "trim": True,
                "cursor": "t3_abc",
            },
            {},
            "/v1/reddit/search",
            {
                "query": "fastapi",
                "after": "t3_abc",
                "sort": "top",
                "timeframe": "month",
                "trim": "true",
                "filter": "posts",
            },
            1,
        ),
        (
            "reddit.search.subreddit",
            "async",
            {
                "platform": "reddit",
                "resource": "subreddit",
                "subreddit": "r/Python",
                "sort_by": "hot",
                "timeframe": "week",
                "cursor": "eyJ0IjoxfQ==",
            },
            {},
            "/v1/reddit/subreddit/search",
            {
                "query": "async",
                "cursor": "eyJ0IjoxfQ==",
                "sort": "hot",
                "timeframe": "week",
                "subreddit": "Python",
            },
            1,
        ),
        (
            "instagram.search.search",
            "coffee",
            {"platform": "instagram"},
            {},
            "/v1/instagram/search",
            {"query": "coffee"},
            1,
        ),
        (
            "instagram.search.popular",
            "coffee",
            {"platform": "instagram", "resource": "popular", "cursor": "pop_2"},
            {},
            "/v1/instagram/search/popular",
            {"query": "coffee", "cursor": "pop_2"},
            1,
        ),
        (
            "instagram.search.hashtag",
            "#python",
            {
                "platform": "instagram",
                "resource": "hashtag",
                "media_type": "reels",
                "cursor": "2",
            },
            {"country_code": "MX", "language": "es"},
            "/v1/instagram/search/hashtag",
            {
                "hashtag": "python",
                "cursor": "2",
                "region": "MX",
                "language": "es",
                "media_type": "reels",
            },
            1,
        ),
        (
            "instagram.search.profiles",
            "acme",
            {"platform": "instagram", "resource": "profiles"},
            {},
            "/v1/instagram/search/profiles",
            {"query": "acme"},
            1,
        ),
        (
            "instagram.search.reels",
            "coffee",
            {
                "platform": "instagram",
                "resource": "reels",
                "start_date": "2026-01-01",
                "end_date": "2026-01-31",
                "page": 2,
            },
            {"country_code": "US", "language": "en"},
            "/v2/instagram/reels/search",
            {
                "query": "coffee",
                "page": "2",
                "region": "US",
                "language": "en",
                "start_date": "2026-01-01",
                "end_date": "2026-01-31",
            },
            1,
        ),
        (
            "threads.search.search",
            "ai",
            {"platform": "threads", "trim": False},
            {},
            "/v1/threads/search",
            {"query": "ai", "trim": "false"},
            1,
        ),
        (
            "threads.search.users",
            "acme",
            {"platform": "threads", "resource": "users"},
            {},
            "/v1/threads/search/users",
            {"query": "acme"},
            1,
        ),
        (
            "youtube.search.search",
            "rust",
            {
                "platform": "youtube",
                "upload_date": "this_month",
                "sort_by": "popular",
                "result_type": "videos",
                "duration": "between_3_and_20_min",
                "include_extras": True,
                "cursor": "cont_yt_1",
            },
            {"country_code": "US"},
            "/v1/youtube/search",
            {
                "query": "rust",
                "continuationToken": "cont_yt_1",
                "region": "US",
                "uploadDate": "this_month",
                "sortBy": "popular",
                "duration": "between_3_and_20_min",
                "type": "videos",
                "includeExtras": "true",
            },
            1,
        ),
        (
            "youtube.search.channel",
            "mcp",
            {"platform": "youtube", "resource": "channel", "handle": "@AcmeDev", "cursor": "c2"},
            {},
            "/v1/youtube/channel/search",
            {"query": "mcp", "continuationToken": "c2", "handle": "AcmeDev"},
            1,
        ),
        (
            "youtube.search.hashtag",
            "#coding",
            {"platform": "youtube", "resource": "hashtag", "result_type": "shorts"},
            {},
            "/v1/youtube/search/hashtag",
            {"hashtag": "coding", "type": "shorts"},
            1,
        ),
        (
            "youtube.search.typeahead",
            "python",
            {"platform": "youtube", "resource": "typeahead"},
            {},
            "/v1/youtube/search/typeahead",
            {"query": "python"},
            1,
        ),
        (
            "facebook.search.videos",
            "demo",
            {"platform": "facebook", "resource": "videos", "cursor": "fbv_2"},
            {},
            "/v1/facebook/search/videos",
            {"query": "demo", "cursor": "fbv_2"},
            1,
        ),
        (
            "facebook.search.events",
            "summit",
            {"platform": "facebook", "resource": "events", "cursor": "fbe_2"},
            {},
            "/v1/facebook/events/search",
            {"query": "summit", "cursor": "fbe_2"},
            1,
        ),
        (
            "facebook.search.marketplace",
            "desk",
            {
                "platform": "facebook",
                "resource": "marketplace",
                "lat": 37.77,
                "lng": -122.42,
                "min_price": 20,
                "max_price": 200,
                "sort_by": "price_ascend",
            },
            {},
            "/v1/facebook/marketplace/search",
            {
                "query": "desk",
                "sort_by": "price_ascend",
                "lat": "37.77",
                "lng": "-122.42",
                "min_price": "20.0",
                "max_price": "200.0",
            },
            1,
        ),
        (
            "facebook.search.marketplace_locations",
            "Austin",
            {"platform": "facebook", "resource": "marketplace_locations"},
            {},
            "/v1/facebook/marketplace/location/search",
            {"query": "Austin"},
            1,
        ),
        (
            "facebook.search.ad_library",
            "acme",
            {
                "platform": "facebook",
                "resource": "ad_library",
                "status": "ACTIVE",
                "media_type": "VIDEO",
                "trim": True,
                "cursor": "AQHR_short",
            },
            {"country_code": "US", "language": "EN"},
            "/v1/facebook/adLibrary/search/ads",
            {
                "query": "acme",
                "cursor": "AQHR_short",
                "country": "US",
                "language": "EN",
                "trim": "true",
                "status": "ACTIVE",
                "media_type": "VIDEO",
            },
            1,
        ),
        (
            "facebook.search.ad_company_ads",
            "ignored-query",
            {
                "platform": "facebook",
                "resource": "ad_company_ads",
                "page_id": "51212153078",
                "status": "ALL",
            },
            {"country_code": "GB", "language": "EN"},
            "/v1/facebook/adLibrary/company/ads",
            {
                "country": "GB",
                "language": "EN",
                "pageId": "51212153078",
                "status": "ALL",
            },
            1,
        ),
        (
            "facebook.search.ad_companies",
            "acme",
            {"platform": "facebook", "resource": "ad_companies"},
            {},
            "/v1/facebook/adLibrary/search/companies",
            {"query": "acme"},
            1,
        ),
        (
            "pinterest.search.search",
            "desk",
            {"platform": "pinterest", "trim": True, "cursor": "pin_2"},
            {},
            "/v1/pinterest/search",
            {"query": "desk", "cursor": "pin_2", "trim": "true"},
            1,
        ),
        (
            "spotify.search.search",
            "synthwave",
            {"platform": "spotify"},
            {},
            "/v1/spotify/search",
            {"query": "synthwave"},
            1,
        ),
        (
            "apple_music.search.search",
            "synthwave",
            {"platform": "apple_music", "result_type": "song"},
            {},
            "/v1/apple-music/search",
            {"query": "synthwave", "type": "song"},
            1,
        ),
        (
            "rumble.search.search",
            "tech",
            {"platform": "rumble", "cursor": "2"},
            {},
            "/v1/rumble/search",
            {"query": "tech", "cursor": "2"},
            1,
        ),
        (
            "flickr.search.search",
            "sunset",
            {"platform": "flickr", "cursor": "2"},
            {},
            "/v1/flickr/search",
            {"query": "sunset", "cursor": "2"},
            1,
        ),
        (
            "cosmos.search.search",
            "architecture",
            {"platform": "cosmos", "cursor": "cursor://recsys/search?last=39&count=500"},
            {},
            "/v1/cosmos/search",
            {"query": "architecture", "cursor": "cursor://recsys/search?last=39&count=500"},
            1,
        ),
        (
            "twitter.search.posts",
            "polyweb",
            {"platform": "twitter", "cursor": "2"},
            {},
            "/v1/twitter/search/posts",
            {"query": "polyweb", "cursor": "2"},
            1,
        ),
        (
            "tiktok.search.keyword",
            "coffee",
            {
                "platform": "tiktok",
                "date_posted": "this-week",
                "sort_by": "most-liked",
                "cursor": "30",
            },
            {"country_code": "US"},
            "/v1/tiktok/search/keyword",
            {
                "query": "coffee",
                "cursor": "30",
                "region": "US",
                "date_posted": "this-week",
                "sort_by": "most-liked",
            },
            1,
        ),
        (
            "tiktok.search.top",
            "coffee",
            {"platform": "tiktok", "resource": "top", "date_posted": "this-month", "cursor": "30"},
            {},
            "/v1/tiktok/search/top",
            {"query": "coffee", "cursor": "30", "publish_time": "this-month"},
            1,
        ),
        (
            "tiktok.search.hashtag",
            "#coding",
            {"platform": "tiktok", "resource": "hashtag", "cursor": "20"},
            {},
            "/v1/tiktok/search/hashtag",
            {"hashtag": "coding", "cursor": "20"},
            1,
        ),
        (
            "tiktok.search.users",
            "chef",
            {"platform": "tiktok", "resource": "users", "trim": True, "cursor": "30"},
            {},
            "/v1/tiktok/search/users",
            {"query": "chef", "cursor": "30", "trim": "true"},
            1,
        ),
        (
            "tiktok.search.suggestions",
            "coffee",
            {"platform": "tiktok", "resource": "suggestions"},
            {"country_code": "US"},
            "/v1/tiktok/search/suggestions",
            {"query": "coffee", "region": "US"},
            1,
        ),
        (
            "tiktok.search.shop",
            "earbuds",
            {"platform": "tiktok", "resource": "shop", "page": 2},
            {"country_code": "US"},
            "/v1/tiktok/shop/search",
            {"query": "earbuds", "page": "2", "region": "US"},
            1,
        ),
        (
            "tiktok.ad_library.search",
            "ignored-when-advertiser-set",
            {
                "platform": "tiktok",
                "resource": "ad_library",
                "advertiser_name": "Acme Corp",
                "adv_biz_ids": "biz_1",
                "sort_by": "impression,desc",
                "ages": "18-24,25-34",
                "ad_reach": "10K-100K",
            },
            {"country_code": "DE"},
            "/v1/tiktok/ad-library/search",
            {
                "region": "DE",
                "sort": "impression,desc",
                "advertiser_name": "Acme Corp",
                "adv_biz_ids": "biz_1",
                "ages": "18-24,25-34",
                "ad_reach": "10K-100K",
            },
            1,
        ),
    ],
)
def test_search_dispatch_covers_all_40_get_routes_and_wire_mappings(
    route_id: str,
    query: str,
    opts: dict[str, Any],
    extra: dict[str, Any],
    exp_path: str,
    exp_params: dict[str, str],
    exp_credits: int,
) -> None:
    wire = build_scrapecreators_search_request(_req(query, opts, **extra))
    # Ensure every single GET route in SEARCH_ROUTES is exercised by this table
    assert wire.descriptor.route_id == route_id
    assert wire.method == "GET"
    assert wire.url == f"{SCRAPECREATORS_BASE_URL}{exp_path}"
    expected_params = {
        ("paginationToken" if route_id == "linkedin.search.ads" and k == "cursor" else k): v
        for k, v in exp_params.items()
    }
    assert dict(wire.query_params) == expected_params
    assert wire.json_body is None
    assert wire.max_credits == exp_credits

    # TikTok Ad Library also forwards query when advertiser_name is omitted
    if route_id == "tiktok.ad_library.search":
        q_wire = build_scrapecreators_search_request(
            _req("sneakers", {"platform": "tiktok", "resource": "ad_library"}, country_code="FR")
        )
        assert dict(q_wire.query_params) == {"query": "sneakers", "region": "FR"}


def test_search_dispatch_fail_closed_on_unsupported_filters_and_bad_selectors() -> None:
    # Top-level unsupported filters fail closed on SearchRequest and direct dispatch
    for kwargs, match in (
        ({"mode": "fast"}, "mode"),
        ({"extra_bundles": 1}, "extra_bundles"),
        ({"domains": ("example.com",)}, "domains"),
        ({"language": "en"}, "language filter is not supported"),
    ):
        with pytest.raises(ValidationError, match=match):
            _req("polyweb", {"platform": "google"}, **kwargs)
        plain = _req("polyweb", None, **kwargs)
        with pytest.raises(ValueError, match=match):
            build_scrapecreators_search_request(plain)

    # ZDR is rejected fail-closed both on SearchRequest and providerOptions.scrapecreators
    with pytest.raises(ValidationError, match=r"extra_forbidden|Extra inputs"):
        _req("polyweb", {"platform": "google"}, zero_data_retention=True)
    with pytest.raises(ValidationError, match=r"extra_forbidden|Extra inputs"):
        _req("polyweb", {"platform": "google", "zero_data_retention": True})

    # Unsupported country_code / language on routes lacking geo/language params fail closed
    for opts, kwargs, match in (
        (
            {"platform": "linkedin", "resource": "jobs"},
            {"country_code": "US"},
            "country_code filter is not supported",
        ),
        (
            {"platform": "reddit"},
            {"country_code": "US"},
            "country_code filter is not supported",
        ),
        (
            {"platform": "tiktok", "resource": "ad_library"},
            {"country_code": "US"},
            "invalid value for 'region'",
        ),
        (
            {"platform": "tiktok", "resource": "shop"},
            {"country_code": "ZZ"},
            "invalid value for 'region'",
        ),
        (
            {"platform": "youtube"},
            {"language": "en"},
            "language filter is not supported",
        ),
        # LinkedIn jobs date_posted allows only last-24-hours | last-week
        (
            {"platform": "linkedin", "resource": "jobs", "date_posted": "last-month"},
            {},
            "invalid value for 'date_posted'",
        ),
        # Missing geo / company / subreddit / handle selectors
        ({"platform": "facebook", "resource": "marketplace"}, {}, "lat, lng"),
        ({"platform": "facebook", "resource": "ad_company_ads"}, {}, "page_id, company_name"),
        ({"platform": "google", "resource": "company_ads"}, {}, "domain, advertiser_id"),
        ({"platform": "reddit", "resource": "subreddit"}, {}, "subreddit"),
        ({"platform": "youtube", "resource": "channel"}, {}, "handle"),
    ):
        with pytest.raises(ValidationError, match=match):
            _req("polyweb", opts, **kwargs)

    # Blank hashtag / bad subreddit URL / bad channel handle fail closed
    with pytest.raises(ValidationError, match="hashtag query"):
        _req("###", {"platform": "tiktok", "resource": "hashtag"})
    with pytest.raises(ValueError, match="subreddit must be a subreddit name"):
        build_scrapecreators_search_request(
            _req(
                "async",
                {
                    "platform": "reddit",
                    "resource": "subreddit",
                    "subreddit": "https://reddit.com/r/python",
                },
            )
        )
    with pytest.raises(ValueError, match="valid subreddit"):
        build_scrapecreators_search_request(
            _req("async", {"platform": "reddit", "resource": "subreddit", "subreddit": "r/"})
        )
    with pytest.raises(ValueError, match="invalid handle"):
        build_scrapecreators_search_request(
            _req("mcp", {"platform": "youtube", "resource": "channel", "handle": "@"})
        )


def test_post_overflow_strictly_scoped_to_facebook_ad_library_routes_with_equivalence() -> None:
    threshold = SCRAPECREATORS_POST_FALLBACK_THRESHOLD_BYTES
    search_post_paths = {p for p, d in POST_FALLBACK_ROUTES.items() if d.primitive == "search"}
    assert search_post_paths == {
        "/v1/facebook/adLibrary/search/ads",
        "/v1/facebook/adLibrary/company/ads",
    }

    # Exact 8192 vs 8193 byte boundary on facebook.search.ad_library
    probe = build_scrapecreators_search_request(
        _req(
            "acme", {"platform": "facebook", "resource": "ad_library", "cursor": "x", "trim": True}
        )
    )
    pad_exact = threshold - probe.encoded_get_url_bytes + 1
    at_limit = build_scrapecreators_search_request(
        _req(
            "acme",
            {
                "platform": "facebook",
                "resource": "ad_library",
                "cursor": "x" * pad_exact,
                "trim": True,
            },
        )
    )
    over_limit = build_scrapecreators_search_request(
        _req(
            "acme",
            {
                "platform": "facebook",
                "resource": "ad_library",
                "cursor": "x" * (pad_exact + 1),
                "trim": True,
            },
        )
    )
    assert at_limit.encoded_get_url_bytes == threshold and at_limit.method == "GET"
    assert at_limit.descriptor.route_id == "facebook.search.ad_library"
    assert at_limit.query_params["trim"] == "true" and at_limit.json_body is None

    assert over_limit.encoded_get_url_bytes == threshold + 1 and over_limit.method == "POST"
    assert over_limit.descriptor.route_id == "facebook.search.ad_library.post"
    assert dict(over_limit.query_params) == {}
    assert over_limit.json_body is not None
    assert over_limit.json_body["trim"] is True
    assert over_limit.json_body["cursor"] == "x" * (pad_exact + 1)
    # GET and POST share identical continuation_binding
    assert over_limit.continuation_binding == at_limit.continuation_binding

    # Company ads also switches to POST > 8 KiB
    long_cur = "c" * (threshold + 500)
    co_get = build_scrapecreators_search_request(
        _req(
            "acme",
            {
                "platform": "facebook",
                "resource": "ad_company_ads",
                "page_id": "51212153078",
                "cursor": "short_cur",
            },
        )
    )
    co_post = build_scrapecreators_search_request(
        _req(
            "acme",
            {
                "platform": "facebook",
                "resource": "ad_company_ads",
                "page_id": "51212153078",
                "cursor": long_cur,
            },
        )
    )
    assert co_get.method == "GET" and co_post.method == "POST"
    assert co_post.descriptor.route_id == "facebook.search.ad_company_ads.post"
    assert co_post.json_body is not None and co_post.json_body["pageId"] == "51212153078"
    assert co_post.json_body["cursor"] == long_cur
    assert co_get.continuation_binding == co_post.continuation_binding

    # GET and POST yield identical normalized results & provider_metadata
    sample_ads_payload = {
        "success": True,
        "credits_charged": 1,
        "credits_remaining": 24999,
        "searchResultsCount": 24,
        "searchResults": [
            {
                "ad_archive_id": "ad_101",
                "page_id": "pg_1",
                "page_name": "Acme Ads",
                "is_active": True,
                "start_date": 1797000000,
                "snapshot": {"title": "Launch Offer", "body": {"text": "Try Polyweb today."}},
            }
        ],
        "cursor": None,
    }
    norm_get = normalize_scrapecreators_search_response(
        sample_ads_payload,
        descriptor=at_limit.descriptor,
        query="acme",
        continuation_binding=at_limit.continuation_binding,
        now=FIXED_NOW,
    )
    norm_post = normalize_scrapecreators_search_response(
        sample_ads_payload,
        descriptor=over_limit.descriptor,
        query="acme",
        continuation_binding=over_limit.continuation_binding,
        now=FIXED_NOW,
    )
    assert norm_get == norm_post
    assert norm_get.provider_metadata["route_id"] == "facebook.search.ad_library"
    assert "next_cursor" not in norm_get.provider_metadata

    # All non-fallback Search routes NEVER switch to unsupported POST even with >8 KiB cursor
    for opts in (
        {"platform": "reddit", "cursor": long_cur},
        {"platform": "youtube", "cursor": long_cur},
        {"platform": "cosmos", "cursor": long_cur},
        {"platform": "tiktok", "resource": "ad_library", "cursor": long_cur},
    ):
        non_post = build_scrapecreators_search_request(_req("acme", opts))
        assert non_post.encoded_get_url_bytes > threshold
        assert non_post.method == "GET"
        assert non_post.json_body is None


@pytest.mark.parametrize(
    ("route_id", "payload", "exp_min_results", "exp_cursor", "exp_url_prefix"),
    [
        (
            "google.search.search",
            {
                "success": True,
                "credits_charged": 1,
                "credits_remaining": 99,
                "results": [
                    {
                        "title": "<b>Polyweb</b> Docs",
                        "url": "https://docs.example.com/intro?utm_source=x#top",
                        "description": "Unified search proxy.",
                    }
                ],
                "next_page": 2,
            },
            1,
            "2",
            "https://docs.example.com/intro",
        ),
        (
            "google.search.company_ads",
            {
                "success": True,
                "ads": [
                    {
                        "advertiserId": "AR1",
                        "creativeId": "CR1",
                        "format": "TEXT",
                        "advertiserName": "Acme Corp",
                        "lastShown": "2026-12-15",
                    }
                ],
                "cursor": "CgoAP7z%2F%3D",
                "number_of_ads_estimate": 42,
            },
            1,
            "CgoAP7z%2F%3D",
            "https://adstransparency.google.com/advertiser/AR1/creative/CR1",
        ),
        (
            "google.search.ad_advertisers",
            {
                "success": True,
                "advertisers": [
                    {
                        "name": "Acme Ltd",
                        "advertiser_id": "AR9",
                        "region": "US",
                        "number_of_ads_estimate": 5,
                    }
                ],
                "websites": [{"domain": "acme.example.com"}],
            },
            2,
            None,
            "https://adstransparency.google.com/advertiser/AR9",
        ),
        (
            "linkedin.search.jobs",
            {
                "success": True,
                "jobs": [
                    {
                        "id": "j1",
                        "url": "https://www.linkedin.com/jobs/view/j1",
                        "title": "Staff Engineer",
                        "company": {"name": "Acme Labs"},
                        "location": "Remote",
                        "date_posted": "2026-12-15",
                    }
                ],
                "cursor": "10",
            },
            1,
            "10",
            "https://www.linkedin.com/jobs/view/j1",
        ),
        (
            "linkedin.search.posts",
            {
                "success": True,
                "posts": [
                    {
                        "url": "https://www.linkedin.com/posts/acme_1",
                        "description": "Shipped v2!",
                        "datePublished": "2026-12-15",
                        "author": {"name": "Jordan"},
                    }
                ],
                "cursor": "2",
            },
            1,
            "2",
            "https://www.linkedin.com/posts/acme_1",
        ),
        (
            "linkedin.search.ads",
            {
                "success": True,
                "ads": [
                    {
                        "id": "liad1",
                        "headline": "Cloud Infra",
                        "description": "Scale fast",
                        "advertiser": "Acme",
                    }
                ],
                "paginationToken": "1587-1788",
                "isLastPage": False,
                "totalAds": 12,
            },
            1,
            "1587-1788",
            "https://www.linkedin.com/ad-library/detail/liad1",
        ),
        (
            "reddit.search.search",
            {
                "success": True,
                "posts": [
                    {
                        "id": "p1",
                        "title": "FastAPI tips",
                        "selftext": "Use async.",
                        "subreddit": "python",
                        "permalink": "/r/python/comments/p1/fastapi_tips/",
                        "created_utc": 1797300000,
                    }
                ],
                "after": "t3_next",
            },
            1,
            "t3_next",
            "https://www.reddit.com/r/python/comments/p1/fastapi_tips/",
        ),
        (
            "reddit.search.subreddit",
            {
                "success": True,
                "posts": [
                    {
                        "id": "p2",
                        "title": "Sub post",
                        "url": "https://www.reddit.com/r/python/comments/p2/sub/",
                        "subreddit": {"name": "python"},
                        "created_at_iso": "2026-12-15T00:00:00Z",
                    }
                ],
                "comments": [],
                "media": [],
                "cursor": "rd_cur_2",
            },
            1,
            "rd_cur_2",
            "https://www.reddit.com/r/python/comments/p2/sub/",
        ),
        (
            "instagram.search.search",
            {
                "success": True,
                "users": [{"username": "acme", "full_name": "Acme"}],
                "places": [{"id": "846", "name": "Acme Hub"}],
                "hashtags": [{"name": "#coffee"}],
                "keywords": [{"name": "espresso"}],
            },
            4,
            None,
            "https://www.instagram.com/acme/",
        ),
        (
            "instagram.search.profiles",
            {
                "success": True,
                "profiles": [
                    {
                        "id": "1",
                        "username": "acme_ig",
                        "full_name": "Acme Studio",
                        "biography": "Building.",
                        "url": "https://www.instagram.com/acme_ig/",
                    }
                ],
                "cursor": "ignored_non_paginated",
            },
            1,
            None,
            "https://www.instagram.com/acme_ig/",
        ),
        (
            "instagram.search.popular",
            {
                "success": True,
                "posts": [{"id": "1", "shortcode": "SC1", "caption": "Pop post"}],
                "cursor": "pop_2",
                "has_more": True,
            },
            1,
            "pop_2",
            "https://www.instagram.com/p/SC1/",
        ),
        (
            "instagram.search.hashtag",
            {
                "success": True,
                "posts": [
                    {
                        "id": "1",
                        "shortcode": "SC2",
                        "url": "https://www.instagram.com/reel/SC2/",
                        "caption": "Tag reel",
                        "taken_at": "2026-12-15T10:00:00Z",
                    }
                ],
                "cursor": "2",
            },
            1,
            "2",
            "https://www.instagram.com/reel/SC2/",
        ),
        (
            "instagram.search.reels",
            {
                "success": True,
                "reels": [
                    {
                        "id": "2",
                        "shortcode": "SC3",
                        "url": "https://www.instagram.com/reel/SC3/",
                        "caption": "Reel search",
                    }
                ],
                "next_page": 2,
            },
            1,
            "2",
            "https://www.instagram.com/reel/SC3/",
        ),
        (
            "threads.search.search",
            {
                "success": True,
                "posts": [
                    {
                        "id": "th1",
                        "code": "ABC",
                        "user": {"username": "acme_th"},
                        "caption": {"text": "Hello Threads"},
                        "taken_at": 1797300000,
                    }
                ],
            },
            1,
            None,
            "https://www.threads.net/@acme_th/post/ABC",
        ),
        (
            "threads.search.users",
            {
                "success": True,
                "users": [{"id": "u1", "username": "acme_th", "full_name": "Acme Threads"}],
            },
            1,
            None,
            "https://www.threads.net/@acme_th",
        ),
        (
            "youtube.search.search",
            {
                "success": True,
                "videos": [
                    {
                        "id": "vid1",
                        "title": "Rust Async",
                        "channel": {"title": "Synth Academy"},
                        "publishedTimeText": "2 days ago",
                        "viewCountInt": 12000,
                    }
                ],
                "playlists": [{"id": "PL1", "title": "Playlist 1"}],
                "channels": [{"id": "UC1", "title": "Channel 1"}],
                "shelves": [{"title": "Related", "items": [{"id": "vid2", "title": "Shelf Vid"}]}],
                "continuationToken": "cont_yt_2",
            },
            4,
            "cont_yt_2",
            "https://www.youtube.com/watch?v=vid1",
        ),
        (
            "youtube.search.channel",
            {
                "success": True,
                "videos": [{"id": "cv1", "title": "Channel Video"}],
                "continuationToken": "cont_ch_2",
            },
            1,
            "cont_ch_2",
            "https://www.youtube.com/watch?v=cv1",
        ),
        (
            "youtube.search.hashtag",
            {
                "success": True,
                "videos": [{"id": "hv1", "title": "Hashtag Video"}],
                "continuationToken": "cont_ht_2",
            },
            1,
            "cont_ht_2",
            "https://www.youtube.com/watch?v=hv1",
        ),
        (
            "youtube.search.typeahead",
            {
                "success": True,
                "data": {
                    "query": "python",
                    "suggestions": [
                        {
                            "text": "pycon",
                            "type": "channel",
                            "channel": {"handle": "@PyCon", "name": "PyCon"},
                        },
                        {"text": "python tutorial", "type": "query"},
                    ],
                },
            },
            2,
            None,
            "https://www.youtube.com/@PyCon",
        ),
        (
            "facebook.search.events",
            {
                "success": True,
                "events": [{"id": "ev1", "name": "Dev Summit", "start_timestamp": 1798279200}],
                "cursor": "ev_2",
            },
            1,
            "ev_2",
            "https://www.facebook.com/events/ev1",
        ),
        (
            "facebook.search.videos",
            {
                "success": True,
                "videos": [
                    {"id": "fbv1", "url": "https://www.facebook.com/reel/1/", "title": "FB Clip"}
                ],
                "cursor": "fbv_2",
                "has_more": True,
            },
            1,
            "fbv_2",
            "https://www.facebook.com/reel/1/",
        ),
        (
            "facebook.search.marketplace",
            {
                "success": True,
                "listings": [
                    {
                        "id": "mk1",
                        "title": "Standing Desk",
                        "price": {"amount": "150.00", "currency": "USD"},
                        "location": {"city": "SF"},
                    }
                ],
                "cursor": "mk_2",
                "has_next_page": True,
            },
            1,
            "mk_2",
            "https://www.facebook.com/marketplace/item/mk1",
        ),
        (
            "facebook.search.marketplace_locations",
            {
                "success": True,
                "locations": [
                    {
                        "name": "Austin",
                        "subtitle": "Austin, TX",
                        "page_id": "108120",
                        "city": "Austin",
                        "postal_code": "78701",
                    }
                ],
            },
            1,
            None,
            "https://www.facebook.com/marketplace/108120/",
        ),
        (
            "facebook.search.ad_companies",
            {
                "success": True,
                "searchResults": [{"page_id": "512121", "name": "Acme Co", "category": "Tech"}],
            },
            1,
            None,
            "https://www.facebook.com/ads/library/?active_status=all",
        ),
        (
            "pinterest.search.search",
            {
                "success": True,
                "pins": [{"id": "pin1", "title": "Desk Setup", "description": "Clean desk"}],
                "cursor": "pin_next",
            },
            1,
            "pin_next",
            "https://www.pinterest.com/pin/pin1/",
        ),
        (
            "spotify.search.search",
            {
                "success": True,
                "tracksV2": [
                    {
                        "id": "trk1",
                        "__typename": "Track",
                        "name": "Synth Night",
                        "uri": "spotify:track:trk1",
                        "releaseDate": {"isoString": "2026-11-01T00:00:00Z"},
                    }
                ],
                "artists": [{"id": "art1", "__typename": "Artist", "profile": {"name": "Synth"}}],
                "topResultsV2": [{"id": "trk1", "__typename": "Track", "name": "Synth Night"}],
            },
            2,
            None,
            "https://open.spotify.com/track/trk1",
        ),
        (
            "apple_music.search.search",
            {
                "success": True,
                "data": {
                    "results": [
                        {
                            "id": "am1",
                            "kind": "song",
                            "title": "Neon",
                            "artist_name": "Synth",
                            "url": "https://music.apple.com/us/song/neon/am1",
                        }
                    ]
                },
            },
            1,
            None,
            "https://music.apple.com/us/song/neon/am1",
        ),
        (
            "rumble.search.search",
            {
                "success": True,
                "videos": [
                    {
                        "id": "r1",
                        "url": "https://rumble.com/v1-demo.html",
                        "title": "Demo",
                        "publishedAt": "2026-12-14T12:00:00Z",
                    }
                ],
                "cursor": 2,
            },
            1,
            "2",
            "https://rumble.com/v1-demo.html",
        ),
        (
            "flickr.search.search",
            {
                "success": True,
                "posts": [
                    {
                        "id": "f1",
                        "url": "https://www.flickr.com/photos/synth/f1/",
                        "title": "Sunset",
                        "description": "Golden hour",
                    }
                ],
                "cursor": "2",
                "has_more": True,
            },
            1,
            "2",
            "https://www.flickr.com/photos/synth/f1/",
        ),
        (
            "cosmos.search.search",
            {
                "success": True,
                "items": [
                    {"id": 547, "caption": "Minimal interior", "created_at": "2026-12-14T00:00:00Z"}
                ],
                "cursor": "cursor://recsys/search?last=39&count=500",
                "has_more": True,
                "result_count": 1,
            },
            1,
            "cursor://recsys/search?last=39&count=500",
            "https://www.cosmos.so/e/547",
        ),
        (
            "twitter.search.posts",
            {
                "success": True,
                "posts": [
                    {
                        "rest_id": "999",
                        "url": "https://x.com/synth_dev/status/999",
                        "views": {"count": "4200"},
                        "legacy": {
                            "full_text": "Shipping search discovery!",
                            "created_at": "Tue Dec 15 12:00:00 +0000 2026",
                            "favorite_count": 50,
                        },
                    }
                ],
                "cursor": "2",
            },
            1,
            "2",
            "https://x.com/synth_dev/status/999",
        ),
        (
            "tiktok.search.keyword",
            {
                "success": True,
                "search_item_list": [
                    {
                        "aweme_info": {
                            "aweme_id": "tt1",
                            "desc": "Espresso dial-in",
                            "author": {"unique_id": "barista"},
                            "create_time": 1797300000,
                        }
                    }
                ],
                "cursor": 30,
            },
            1,
            "30",
            "https://www.tiktok.com/@barista/video/tt1",
        ),
        (
            "tiktok.search.top",
            {
                "success": True,
                "items": [
                    {
                        "id": "tt2",
                        "desc": "Top coffee",
                        "url": "https://www.tiktok.com/@barista/video/tt2",
                        "create_time": "1797300000",
                    }
                ],
                "cursor": 30,
            },
            1,
            "30",
            "https://www.tiktok.com/@barista/video/tt2",
        ),
        (
            "tiktok.search.hashtag",
            {
                "success": True,
                "aweme_list": [
                    {
                        "aweme_id": "tt3",
                        "desc": "Coding tip",
                        "url": "https://www.tiktok.com/@coder/video/tt3",
                    }
                ],
                "cursor": 20,
            },
            1,
            "20",
            "https://www.tiktok.com/@coder/video/tt3",
        ),
        (
            "tiktok.search.users",
            {
                "success": True,
                "users": [
                    {
                        "uid": "u1",
                        "unique_id": "chef_tt",
                        "nickname": "Chef",
                        "follower_count": 9000,
                    }
                ],
                "cursor": 30,
            },
            1,
            "30",
            "https://www.tiktok.com/@chef_tt",
        ),
        (
            "tiktok.search.suggestions",
            {
                "success": True,
                "suggestions": [
                    {"text": "coffee recipe", "position": 0, "language": "en", "score": 0.91}
                ],
            },
            1,
            None,
            "https://www.tiktok.com/search?q=coffee+recipe",
        ),
        (
            "tiktok.search.shop",
            {
                "success": True,
                "query": "earbuds",
                "total_products": 1,
                "products": [
                    {
                        "product_id": "prod1",
                        "title": "Pro Earbuds",
                        "product_price_info": {"sale_price_format": "$29.99"},
                        "seller_info": {"shop_name": "Acme Audio"},
                        "seo_url": {"canonical_url": "https://shop.tiktok.com/product/prod1"},
                    }
                ],
            },
            1,
            None,
            "https://shop.tiktok.com/product/prod1",
        ),
        (
            "tiktok.ad_library.search",
            {
                "success": True,
                "ads": [
                    {
                        "ad_id": "ttad1",
                        "advertiser_name": "Acme EU",
                        "region": "DE",
                        "last_shown_date": 1797300000000,
                    }
                ],
                "total": 42,
                "has_more": True,
                "cursor": "tt_ad_cur_2",
            },
            1,
            "tt_ad_cur_2",
            "https://library.tiktok.com/ads/detail/?ad_id=ttad1",
        ),
    ],
)
def test_search_normalizer_covers_all_discovery_families(
    route_id: str,
    payload: dict[str, Any],
    exp_min_results: int,
    exp_cursor: str | None,
    exp_url_prefix: str,
) -> None:
    desc = ROUTE_BY_ID[route_id]
    norm = normalize_scrapecreators_search_response(
        payload, descriptor=desc, query="test", limit=10, now=FIXED_NOW
    )
    assert len(norm.results) >= exp_min_results
    assert norm.total_results == len(norm.results)
    assert str(norm.results[0].url).startswith(exp_url_prefix)
    assert norm.results[0].title
    assert norm.results[0].source
    assert norm.next_cursor == exp_cursor
    if exp_cursor is None:
        assert "next_cursor" not in norm.provider_metadata
    else:
        assert norm.provider_metadata["next_cursor"] == exp_cursor
    # Never expose raw billing fields or postal_code
    blob = json.dumps(norm.provider_metadata) + json.dumps([r.metadata for r in norm.results])
    for forbidden in ("credits_charged", "credits_remaining", "postal_code"):
        assert forbidden not in blob


def test_search_normalizer_edge_cases_dedup_invalid_urls_caps_errors_and_sanitization() -> None:
    google = ROUTE_BY_ID["google.search.search"]

    # 1. Empty charged results succeed cleanly with absent next_cursor (F03)
    empty = normalize_scrapecreators_search_response(
        {
            "success": True,
            "credits_charged": 1,
            "credits_remaining": 24999,
            "results": [],
            "next_page": None,
        },
        descriptor=google,
        query="empty",
        now=FIXED_NOW,
    )
    assert empty.results == [] and empty.total_results == 0
    assert empty.next_cursor is None and "next_cursor" not in empty.provider_metadata

    # 2. Missing collection key raises ScrapeCreatorsPayloadError (F10 malformed missing_field)
    with pytest.raises(ScrapeCreatorsPayloadError, match="missing expected results"):
        normalize_scrapecreators_search_response(
            {"success": True, "credits_charged": 1, "next_page": 2},
            descriptor=google,
            query="broken",
            now=FIXED_NOW,
        )
    with pytest.raises(ScrapeCreatorsPayloadError):
        normalize_scrapecreators_search_response(["not-a-dict"], descriptor=google, query="x")
    with pytest.raises(ScrapeCreatorsNotFoundError):
        normalize_scrapecreators_search_response(
            {"success": True, "error": "not_found", "errorStatus": 404},
            descriptor=google,
            query="x",
        )
    with pytest.raises(ValueError, match="positive integer"):
        normalize_scrapecreators_search_response(
            {"success": True, "results": []}, descriptor=google, query="x", limit=0
        )

    # 3. Deduplicate URLs, drop invalid/private URLs with safe parse_errors, honor limit
    messy_payload = {
        "success": True,
        "credits_charged": 1,
        "results": [
            "not-a-mapping",
            {"title": "Private", "url": "http://127.0.0.1/secret", "description": "skip"},
            {"title": "XSS", "url": "javascript:alert(1)", "description": "skip"},
            {
                "title": "First <b>Result</b>",
                "url": "https://Example.com/doc?utm_source=abc#frag",
                "description": "Email secret@acme.example key sc_live_1234567890abcdef12345678 (http://127.0.0.1)",
            },
            {
                "title": "Duplicate",
                "url": "https://example.com/doc?fbclid=xyz",
                "description": "Should be deduplicated.",
            },
            {
                "title": "Second Result",
                "url": "https://example.com/two",
                "description": "B" * 600,
            },
            {
                "title": "Third Result",
                "url": "https://example.com/three",
                "description": "Cut by limit.",
            },
        ],
        "next_page": 12,  # Out-of-bounds page 12 treated as terminal (None)
    }
    norm = normalize_scrapecreators_search_response(
        messy_payload, descriptor=google, query="test", limit=2, now=FIXED_NOW
    )
    assert len(norm.results) == 2
    assert [str(r.url) for r in norm.results] == [
        "https://example.com/doc",
        "https://example.com/two",
    ]
    assert len(norm.parse_errors) == 3
    # parse_errors never leak raw URL or payload
    assert "127.0.0.1" not in json.dumps(norm.parse_errors)
    # PII, API keys, and private URLs are redacted while trailing ')' is preserved cleanly
    snip0 = norm.results[0].snippet
    assert "secret@acme.example" not in snip0
    assert "sc_live_1234567890abcdef12345678" not in snip0
    assert "127.0.0.1" not in snip0
    assert "([REDACTED])" in snip0
    assert norm.next_cursor is None and "next_cursor" not in norm.provider_metadata

    # 4. Integration with search_size_caps.py preserves title & url and sets truncated=True
    response = build_scrapecreators_search_response(norm, query="test")
    cap_req = _req("test", {"platform": "google"}, max_chars_per_result=40, max_chars_total=60)
    capped = cap_search_response(response, cap_req, ceiling=100_000)
    assert capped.truncated is True
    assert capped.results[0].title == "First Result"
    assert str(capped.results[0].url) == "https://example.com/doc"
    assert len(capped.results[0].snippet) <= 40
    assert len(capped.results[1].snippet) <= 20
    for r in capped.results:
        assert len(json.dumps(r.metadata).encode("utf-8")) <= MAX_METADATA_BYTES

    # 5. Terminal flags & cursor bounds across routes
    assert (
        extract_next_cursor(
            {"ads": [], "paginationToken": "tok_end", "isLastPage": True},
            ROUTE_BY_ID["linkedin.search.ads"],
        )
        is None
    )
    assert (
        extract_next_cursor(
            {"items": [], "cursor": "null", "has_more": True},
            ROUTE_BY_ID["cosmos.search.search"],
        )
        is None
    )
    assert (
        extract_next_cursor(
            {"jobs": [], "cursor": "991"},
            ROUTE_BY_ID["linkedin.search.jobs"],
        )
        is None
    )
    assert (
        extract_next_cursor(
            {"posts": [], "cursor": "not-an-int"},
            ROUTE_BY_ID["linkedin.search.posts"],
        )
        is None
    )

    # 6. _redact_url_match keeps trailing ')' on bare-origin private URLs & balanced parens
    assert clean_public_text(
        "See (http://127.0.0.1) and (https://en.wikipedia.org/wiki/Python_(lang))."
    ) == ("See ([REDACTED]) and (https://en.wikipedia.org/wiki/Python_(lang)).")

    # 7. All 40 GET Search routes exist; ScrapeCreators is registered enabled by default
    assert len(SEARCH_ROUTES) == 40
    assert ProviderName.SCRAPECREATORS.value in {p.value for p in ProviderName}
    assert adapter_factory("scrapecreators") is ScrapeCreatorsAdapter
    assert get_provider_configs()[ProviderName.SCRAPECREATORS].enabled is True


def test_twitter_search_note_tweet_and_luhn_platform_urls_preserved() -> None:
    tw = normalize_scrapecreators_search_response(
        {
            "success": True,
            "tweets": [
                {
                    "rest_id": "9900000000000001018",
                    "url": "https://x.com/synth_dev/status/9900000000000001018",
                    "legacy": {"full_text": "Truncated..."},
                    "note_tweet": {
                        "note_tweet_results": {"result": {"text": "Full note tweet search text."}}
                    },
                    "core": {"user_results": {"result": {"core": {"screen_name": "synth_dev"}}}},
                }
            ],
        },
        descriptor=ROUTE_BY_ID["twitter.search.posts"],
        query="polyweb",
        now=FIXED_NOW,
    )
    assert len(tw.results) == 1
    assert str(tw.results[0].url) == "https://x.com/synth_dev/status/9900000000000001018"
    assert "Full note tweet search text." in tw.results[0].snippet
    assert tw.results[0].metadata["author"] == "synth_dev"

    fb = normalize_scrapecreators_search_response(
        {
            "success": True,
            "searchResults": [
                {
                    "ad_archive_id": "9900000000003030",
                    "url": "https://www.facebook.com/ads/library/?id=9900000000003030",
                    "snapshot": {"title": "Synth Ad", "body": {"text": "Promo copy"}},
                }
            ],
        },
        descriptor=ROUTE_BY_ID["facebook.search.ad_library"],
        query="synth",
        now=FIXED_NOW,
    )
    assert [str(r.url) for r in fb.results] == [
        "https://www.facebook.com/ads/library/?id=9900000000003030"
    ]

    pin = normalize_scrapecreators_search_response(
        {
            "success": True,
            "pins": [
                {
                    "id": "990000000000005050",
                    "url": "https://www.pinterest.com/pin/990000000000005050/",
                    "title": "Synth Pin",
                }
            ],
        },
        descriptor=ROUTE_BY_ID["pinterest.search.search"],
        query="synth",
        now=FIXED_NOW,
    )
    assert [str(r.url) for r in pin.results] == [
        "https://www.pinterest.com/pin/990000000000005050/"
    ]

    tt = normalize_scrapecreators_search_response(
        {
            "success": True,
            "search_item_list": [
                {
                    "aweme_info": {
                        "aweme_id": "9900000000000002024",
                        "desc": "Synth TikTok",
                        "author": {"unique_id": "synth"},
                    }
                }
            ],
        },
        descriptor=ROUTE_BY_ID["tiktok.search.keyword"],
        query="synth",
        now=FIXED_NOW,
    )
    assert [str(r.url) for r in tt.results] == [
        "https://www.tiktok.com/@synth/video/9900000000000002024"
    ]


def test_search_remaining_renderers_reddit_pinterest_spotify() -> None:
    # Reddit subreddit search: metadata.author uses real post author, never "r/<subreddit>"
    rd = normalize_scrapecreators_search_response(
        {
            "success": True,
            "posts": [
                {
                    "id": "p1",
                    "subreddit": "python",
                    "author": "synth_poster",
                    "title": "Async tips",
                    "url": "https://www.reddit.com/r/python/comments/p1/async_tips/",
                },
                {
                    "id": "p2",
                    "subreddit": "python",
                    "author": {"name": "dict_author"},
                    "title": "Dict author",
                    "url": "https://www.reddit.com/r/python/comments/p2/dict/",
                },
                {
                    "id": "p3",
                    "subreddit": "python",
                    "title": "No author",
                    "url": "https://www.reddit.com/r/python/comments/p3/no_author/",
                },
            ],
        },
        descriptor=ROUTE_BY_ID["reddit.search.subreddit"],
        query="async",
        now=FIXED_NOW,
    )
    assert rd.results[0].source == "r/python"
    assert rd.results[0].metadata["author"] == "synth_poster"
    assert rd.results[1].metadata["author"] == "dict_author"
    assert rd.results[2].metadata.get("author") is None

    # Pinterest search: real pinner beats generic "Uploaded by user"
    pin = normalize_scrapecreators_search_response(
        {
            "success": True,
            "pins": [
                {
                    "id": "101",
                    "url": "https://www.pinterest.com/pin/101/",
                    "title": "Desk Idea",
                    "domain": "Uploaded by user",
                    "pinner": {"username": "synth_pin", "fullName": "Synth Pinner"},
                },
                {
                    "id": "102",
                    "url": "https://www.pinterest.com/pin/102/",
                    "title": "Bare Upload",
                    "domain": "Uploaded by user",
                },
            ],
        },
        descriptor=ROUTE_BY_ID["pinterest.search.search"],
        query="desk",
        now=FIXED_NOW,
    )
    assert pin.results[0].source == "Synth Pinner"
    assert pin.results[1].source == "pinterest"

    # Spotify search: topResultsV2 (incl. section containers) + artists/albums/playlists/tracks
    sp = normalize_scrapecreators_search_response(
        {
            "success": True,
            "topResultsV2": [
                {
                    "item": {
                        "data": {
                            "__typename": "Track",
                            "uri": "spotify:track:top1",
                            "name": "Top Track",
                            "artists": [{"profile": {"name": "Synth Band"}}],
                            "albumOfTrack": {"name": "Neon Album"},
                            "duration": {"totalMilliseconds": 195000},
                        }
                    }
                },
                {
                    "sectionType": "PLAYLISTS",
                    "items": [
                        {
                            "__typename": "PlaylistResponseWrapper",
                            "data": {
                                "__typename": "Playlist",
                                "name": "Deep Synth Mix",
                                "description": "",
                                "uri": "spotify:playlist:pl_top1",
                                "ownerV2": {
                                    "__typename": "UserResponseWrapper",
                                    "data": {
                                        "__typename": "User",
                                        "name": "Synth Curator",
                                        "username": "synth_curator",
                                    },
                                },
                            },
                        },
                        {
                            "__typename": "PlaylistResponseWrapper",
                            "data": {
                                "__typename": "Playlist",
                                "name": "Handle Mix",
                                "description": "",
                                "uri": "spotify:playlist:pl_top2",
                                "ownerV2": {
                                    "__typename": "UserResponseWrapper",
                                    "data": {"__typename": "User", "username": "only_handle"},
                                },
                            },
                        },
                    ],
                },
            ],
            "tracksV2": [
                {"id": "top1", "__typename": "Track", "name": "Top Track"},
            ],
            "albumsV2": [
                {
                    "data": {
                        "__typename": "Album",
                        "uri": "spotify:album:alb1",
                        "name": "Neon Album",
                        "artists": {"items": [{"profile": {"name": "Album Act"}}]},
                        "date": {"year": 2025},
                    }
                }
            ],
            "playlists": [
                {
                    "data": {
                        "__typename": "Playlist",
                        "uri": "spotify:playlist:pl1",
                        "name": "Focus Mix",
                        "ownerV2": {"data": {"name": "Playlist Host"}},
                    }
                }
            ],
            "artists": [
                {
                    "data": {
                        "__typename": "Artist",
                        "uri": "spotify:artist:art1",
                        "profile": {"name": "Solo Synth"},
                    }
                }
            ],
        },
        descriptor=ROUTE_BY_ID["spotify.search.search"],
        query="synth",
        now=FIXED_NOW,
    )
    assert sp.parse_errors == ()
    assert len(sp.results) == 6
    assert str(sp.results[0].url) == "https://open.spotify.com/track/top1"
    assert sp.results[0].source == "Synth Band"
    assert sp.results[0].snippet == "Synth Band · Neon Album · 3:15"
    assert str(sp.results[1].url) == "https://open.spotify.com/playlist/pl_top1"
    assert sp.results[1].title == "Deep Synth Mix"
    assert sp.results[1].source == "Synth Curator"
    assert sp.results[1].snippet == "Synth Curator"
    assert str(sp.results[2].url) == "https://open.spotify.com/playlist/pl_top2"
    assert sp.results[2].source == "only_handle"
    assert sp.results[2].snippet == "only_handle"
    assert sp.results[3].snippet == "Album Act · 2025"
    assert sp.results[4].title == "Solo Synth" and sp.results[4].snippet == "Spotify artist"
    assert sp.results[5].source == "Playlist Host" and sp.results[5].snippet == "Playlist Host"

    # Wrapped entity in topResultsV2 that also has an 'items' key is NOT flattened as a container
    sp_wrap = normalize_scrapecreators_search_response(
        {
            "success": True,
            "topResultsV2": [
                {
                    "data": {
                        "__typename": "Album",
                        "uri": "spotify:album:keep1",
                        "name": "Wrapped Album",
                    },
                    "items": [{"uri": "spotify:track:ignored"}],
                }
            ],
        },
        descriptor=ROUTE_BY_ID["spotify.search.search"],
        query="synth",
        now=FIXED_NOW,
    )
    assert sp_wrap.parse_errors == ()
    assert [str(r.url) for r in sp_wrap.results] == ["https://open.spotify.com/album/keep1"]


def test_search_remaining_renderers_snippets_shop_and_fb_carousel() -> None:
    # Instagram search & profiles: non-empty informative snippets across buckets
    ig = normalize_scrapecreators_search_response(
        {
            "success": True,
            "users": [
                {"id": "u1", "username": "synth_ig", "is_verified": True, "follower_count": 4200}
            ],
            "hashtags": [{"id": "h1", "name": "synthwave"}],
            "places": [{"id": "p1", "title": "Synth Cafe"}],
            "keywords": [{"id": "k1", "name": "analog"}],
        },
        descriptor=ROUTE_BY_ID["instagram.search.search"],
        query="synth",
        now=FIXED_NOW,
    )
    assert all(r.snippet for r in ig.results)
    assert ig.results[0].snippet == "@synth_ig · Verified · 4,200 followers · Instagram user"
    assert "#synthwave · Instagram hashtag" in [r.snippet for r in ig.results]
    assert "Synth Cafe · Instagram place" in [r.snippet for r in ig.results]
    assert "analog · Instagram keyword" in [r.snippet for r in ig.results]

    ig_prof = normalize_scrapecreators_search_response(
        {"success": True, "users": [{"id": "u2", "username": "synth_p", "follower_count": 900}]},
        descriptor=ROUTE_BY_ID["instagram.search.profiles"],
        query="synth",
        now=FIXED_NOW,
    )
    assert ig_prof.results[0].snippet == "@synth_p · 900 followers · Instagram profile"

    # TikTok users keep signature bio while non-TikTok search ignores opaque signature tokens
    tt_u = normalize_scrapecreators_search_response(
        {
            "success": True,
            "user_list": [
                {
                    "user_info": {
                        "uid": "1",
                        "unique_id": "synth_tt",
                        "follower_count": 12000,
                        "aweme_count": 45,
                        "custom_verify": "Verified Creator",
                    }
                },
                {"user_info": {"uid": "2", "url": "https://www.tiktok.com/@anon"}},
                {
                    "user_info": {
                        "uid": "3",
                        "unique_id": "sig_tt",
                        "signature": "Synthetic TikTok bio",
                    }
                },
            ],
        },
        descriptor=ROUTE_BY_ID["tiktok.search.users"],
        query="synth",
        now=FIXED_NOW,
    )
    assert tt_u.results[0].snippet == "@synth_tt · Verified Creator · 12,000 followers · 45 videos"
    assert tt_u.results[1].snippet == "TikTok user"
    assert tt_u.results[2].snippet == "Synthetic TikTok bio"

    non_tt_sig = normalize_scrapecreators_search_response(
        {
            "success": True,
            "posts": [
                {
                    "id": "p1",
                    "code": "C1",
                    "user": {"username": "synth_th"},
                    "signature": "WyJhbm9uOnN5bnRoIiwxLDBd",
                }
            ],
        },
        descriptor=ROUTE_BY_ID["threads.search.search"],
        query="synth",
        now=FIXED_NOW,
    )
    assert "WyJhbm9u" not in non_tt_sig.results[0].title
    assert "WyJhbm9u" not in non_tt_sig.results[0].snippet

    th_u = normalize_scrapecreators_search_response(
        {
            "success": True,
            "users": [
                {"id": "t1", "username": "synth_th", "is_verified": True},
                {"id": "t2", "url": "https://www.threads.net/@fallback"},
            ],
        },
        descriptor=ROUTE_BY_ID["threads.search.users"],
        query="synth",
        now=FIXED_NOW,
    )
    assert th_u.results[0].snippet == "@synth_th · Verified"
    assert th_u.results[1].snippet == "Threads user"

    # TikTok shop: internal promotion_label_* and warehouse_label_* IDs stripped
    tt_shop = normalize_scrapecreators_search_response(
        {
            "success": True,
            "products": [
                {
                    "product_id": "pr1",
                    "title": "Synth Lamp",
                    "product_label": "promotion_label_flash_99",
                    "category": "warehouse_label_us_east_1",
                    "price": "$19.99",
                },
                {
                    "product_id": "pr2",
                    "title": "Synth Desk",
                    "product_label": "warehouse_label_hub_2",
                    "category": "promotion_label_internal_42",
                    "price": "$49.99",
                },
            ],
        },
        descriptor=ROUTE_BY_ID["tiktok.search.shop"],
        query="lamp",
        now=FIXED_NOW,
    )
    for hit, price in zip(tt_shop.results, ("$19.99", "$49.99"), strict=True):
        assert "promotion_label_" not in hit.snippet
        assert "warehouse_label_" not in hit.snippet
        assert price in hit.snippet
        assert hit.metadata.get("category") is None

    # Facebook ad library: carousel cards + placeholder filtering + real body over bare page_name
    fb_ads = normalize_scrapecreators_search_response(
        {
            "success": True,
            "searchResults": [
                {
                    "ad_archive_id": "ad1",
                    "url": "https://www.facebook.com/ads/library/?id=ad1",
                    "page_name": "Synth Brand",
                    "snapshot": {
                        "title": "{{product.name}}",
                        "body": {"text": "{{product.description}}"},
                        "cards": [
                            {"title": "Spring Kit", "body": {"text": "Save 20% today"}},
                            "ignored-non-mapping",
                            {"title": "Bundle", "body": "Free shipping"},
                        ],
                    },
                },
                {
                    "ad_archive_id": "ad2",
                    "url": "https://www.facebook.com/ads/library/?id=ad2",
                    "page_name": "Synth Brand",
                    "snapshot": {
                        "title": "{{a}} Launch faster {{b}}",
                        "body": {"text": "Get {{product.name}} today.\nSecond line."},
                        "cards": [{"body": {"text": "Bonus card copy"}}],
                    },
                },
                {
                    "ad_archive_id": "ad3",
                    "url": "https://www.facebook.com/ads/library/?id=ad3",
                    "page_name": "Fallback Advertiser",
                    "snapshot": {"caption": "{{product.brand}}"},
                },
                {
                    "ad_archive_id": "ad4",
                    "url": "https://www.facebook.com/ads/library/?id=ad4",
                    "page_name": "Brand Co",
                    "snapshot": {"caption": "Visit {{product.brand}} store"},
                },
            ],
        },
        descriptor=ROUTE_BY_ID["facebook.search.ad_library"],
        query="synth",
        now=FIXED_NOW,
    )
    assert fb_ads.results[0].title == "Spring Kit"
    assert fb_ads.results[0].snippet == "Spring Kit · Save 20% today · Bundle · Free shipping"
    assert "{{" not in fb_ads.results[0].title and "{{" not in fb_ads.results[0].snippet
    assert fb_ads.results[1].title == "Launch faster"
    assert "Get today." in fb_ads.results[1].snippet and "{{" not in fb_ads.results[1].snippet
    assert "Bonus card copy" in fb_ads.results[1].snippet
    assert fb_ads.results[2].title == "Fallback Advertiser"
    assert "{{" not in fb_ads.results[2].snippet
    assert fb_ads.results[3].snippet == "Visit store" and "{{" not in fb_ads.results[3].snippet
