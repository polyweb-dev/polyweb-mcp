"""ScrapeCreators plugin wire behavior, billing, shared cache, and fault tests."""

from __future__ import annotations

import asyncio
import json
import random
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.requests import Request

from polyweb_provider_mock.app import MockApplication
from polyweb_provider_mock.faults import FaultKind, FaultParams, FaultSpec
from polyweb_provider_mock.providers import discover
from polyweb_provider_mock.providers.base import ErrorContext, ErrorKind
from polyweb_provider_mock.store import MockStore

_HOST = {"Host": "api.scrapecreators.com"}


class _Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def _key(store: MockStore, label: str) -> str:
    return next(k.key for k in store.keys("scrapecreators") if k.label == label)


def _hdr(key: str) -> dict[str, str]:
    return {**_HOST, "x-api-key": key}


@pytest.fixture
def sc_keys(store: MockStore) -> dict[str, str]:
    return {
        "a": _key(store, "team-a-primary"),
        "b": _key(store, "team-a-secondary"),
        "capped": _key(store, "team-a-capped"),
        "c": _key(store, "team-b-primary"),
    }


async def test_discovery_seed_auth_real_key_rejection_and_not_found(
    client: httpx.AsyncClient, store: MockStore, sc_keys: dict[str, str]
) -> None:
    plugin = discover()["scrapecreators"]
    assert plugin.hosts == frozenset({"api.scrapecreators.com"})
    assert all(v.startswith("sc_mock") and len(v) == 35 for v in sc_keys.values())
    assert ("POLYWEB_SCRAPECREATORS_API_KEY", sc_keys["a"]) in store.export_keys()

    real_looking = "sc_live_REALKEYSHOULDNEVERBEACCEPTED99999"
    for headers, params, expected_label in (
        (_HOST, {"query": "x"}, "missing-key"),
        ({**_HOST, "x-api-key": "   "}, {"query": "x"}, "missing-key"),
        (_HOST, {"query": "x", "api_key": real_looking}, "missing-key"),
        ({**_HOST, "Authorization": f"Bearer {sc_keys['a']}"}, {"query": "x"}, "missing-key"),
        ({**_HOST, "x-api-key": real_looking}, {"query": "x"}, "invalid-key"),
    ):
        resp = await client.get("/v1/google/search", params=params, headers=headers)
        assert resp.status_code == 401
        body = resp.json()
        assert body["success"] is False and body["error"] == "unauthorized"
        assert body["errorStatus"] == 401 and body["credits_charged"] == 0
        assert "credits_remaining" not in body
        entry = store.log_tail("scrapecreators")[-1]
        assert entry.key_label == expected_label
        assert real_looking not in entry.model_dump_json()

    store.set_key_status("scrapecreators", "team-a-secondary", "revoked")
    revoked = await client.get(
        "/v1/google/search", params={"query": "x"}, headers=_hdr(sc_keys["b"])
    )
    assert revoked.status_code == 401 and revoked.json()["error"] == "unauthorized"
    assert store.account("scrapecreators", "sc-team-alpha").credits_used == 0

    missing = await client.get("/v1/does-not-exist", headers=_hdr(sc_keys["a"]))
    wrong_method = await client.post(
        "/v1/google/search", json={"query": "x"}, headers=_hdr(sc_keys["a"])
    )
    assert missing.status_code == 404 and missing.json()["error"] == "not_found"
    assert wrong_method.status_code == 405 and wrong_method.json()["error"] == "method_not_allowed"


async def test_account_credit_balance_text_plain_team_isolation_and_counters(
    client: httpx.AsyncClient, store: MockStore, sc_keys: dict[str, str]
) -> None:
    bal_a = await client.get("/v1/account/credit-balance", headers=_hdr(sc_keys["a"]))
    assert bal_a.status_code == 200
    assert bal_a.headers["content-type"].startswith("text/plain")
    assert json.loads(bal_a.text) == {
        "success": True,
        "creditCount": 25000,
        "message": "You have 25000 credits remaining.",
    }

    r1 = await client.get(
        "/v1/google/search", params={"query": "alpha"}, headers=_hdr(sc_keys["a"])
    )
    r2 = await client.get("/v1/google/search", params={"query": "beta"}, headers=_hdr(sc_keys["b"]))
    r_aud = await client.get(
        "/v1/tiktok/user/audience", params={"handle": "acme"}, headers=_hdr(sc_keys["a"])
    )
    assert r1.json()["credits_remaining"] == 24999 and r1.json()["credits_charged"] == 1
    assert r2.json()["credits_remaining"] == 24998 and r2.json()["credits_charged"] == 1
    assert r_aud.json()["credits_remaining"] == 24972 and r_aud.json()["credits_charged"] == 26

    bal_b = await client.get("/v1/account/credit-balance", headers=_hdr(sc_keys["b"]))
    assert json.loads(bal_b.text)["creditCount"] == 24972

    bal_c = await client.get("/v1/account/credit-balance", headers=_hdr(sc_keys["c"]))
    assert json.loads(bal_c.text)["creditCount"] == 100
    rc = await client.get(
        "/v1/google/search", params={"query": "gamma"}, headers=_hdr(sc_keys["c"])
    )
    assert rc.json()["credits_remaining"] == 99
    assert store.account("scrapecreators", "sc-team-alpha").remaining == 24972
    assert store.account("scrapecreators", "sc-team-beta").remaining == 99

    usage_a = await client.get(
        "/v1/account/get-api-usage",
        params={"endpoint": "/v1/google/search", "statusCode": "200"},
        headers=_hdr(sc_keys["a"]),
    )
    usage_c = await client.get(
        "/v1/account/get-api-usage",
        params={"endpoint": "/v1/google/search"},
        headers=_hdr(sc_keys["c"]),
    )
    daily_a = await client.get("/v1/account/get-daily-usage-count", headers=_hdr(sc_keys["a"]))
    top_a = await client.get("/v1/account/get-most-used-routes", headers=_hdr(sc_keys["a"]))
    assert len(usage_a.json()) == 2 and len(usage_c.json()) == 1
    assert daily_a.status_code == 200 and daily_a.json()[0]["total_credits"] == "28"
    assert top_a.status_code == 200
    top_rows = {r["base_endpoint"]: r for r in top_a.json()}
    assert all(not ep.startswith("/v1/account/") for ep in top_rows)
    assert top_rows["/v1/google/search"] == {
        "base_endpoint": "/v1/google/search",
        "call_count": "2",
        "total_credits": "2",
    }
    assert top_rows["/v1/tiktok/user/audience"] == {
        "base_endpoint": "/v1/tiktok/user/audience",
        "call_count": "1",
        "total_credits": "26",
    }
    # Free account routes never debit credits.
    assert store.account("scrapecreators", "sc-team-alpha").remaining == 24972

    counters = (await client.get("/_mock/scrapecreators/counters")).json()
    assert counters["total"] >= 9
    assert counters["by_operation"]["google.search"] == 3
    assert counters["by_key"]["team-a-primary"] >= 4
    assert counters["by_key"]["team-b-primary"] >= 3


@pytest.mark.parametrize(
    ("method", "path", "params", "json_body", "required_keys", "cursor_key"),
    [
        (
            "GET",
            "/v1/google/search",
            {"query": "polyweb", "page": "1"},
            None,
            {"results", "next_page"},
            "next_page",
        ),
        (
            "GET",
            "/v1/google/company/ads",
            {"domain": "example.com"},
            None,
            {"ads", "cursor", "number_of_ads_estimate"},
            "cursor",
        ),
        (
            "GET",
            "/v1/google/ad",
            {"url": "https://adstransparency.google.com/ad/1"},
            None,
            {"advertiserId", "creativeId"},
            None,
        ),
        (
            "GET",
            "/v1/linkedin/company",
            {"url": "https://www.linkedin.com/company/acme"},
            None,
            {"id", "name", "handle", "followers", "paginationToken"},
            None,
        ),
        (
            "GET",
            "/v1/linkedin/profile",
            {"url": "https://www.linkedin.com/in/alex-dev"},
            None,
            {"id", "name", "handle", "headline"},
            None,
        ),
        (
            "GET",
            "/v1/linkedin/search/jobs",
            {"query": "platform", "location": "Remote"},
            None,
            {"jobs", "cursor"},
            "cursor",
        ),
        (
            "GET",
            "/v1/linkedin/search/posts",
            {"query": "mcp"},
            None,
            {"query", "posts", "cursor"},
            "cursor",
        ),
        ("GET", "/v1/reddit/subreddit", {"subreddit": "python"}, None, {"posts", "after"}, "after"),
        ("GET", "/v1/reddit/search", {"query": "fastapi"}, None, {"posts", "after"}, "after"),
        (
            "GET",
            "/v1/reddit/post",
            {"url": "https://www.reddit.com/r/python/comments/abc/x"},
            None,
            {"id", "title", "selftext", "subreddit"},
            None,
        ),
        (
            "GET",
            "/v1/reddit/post/comments",
            {"url": "https://www.reddit.com/r/python/comments/abc/x"},
            None,
            {"post", "comments", "more"},
            "more.cursor",
        ),
        (
            "POST",
            "/v1/reddit/post/comments",
            None,
            {"url": "https://www.reddit.com/r/python/comments/abc/x", "cursor": "cur:long:p2"},
            {"post", "comments", "more"},
            None,
        ),
        ("GET", "/v1/instagram/profile", {"handle": "acme_studio"}, None, {"data", "status"}, None),
        (
            "GET",
            "/v1/instagram/search/profiles",
            {"query": "acme"},
            None,
            {"query", "source", "profiles", "cursor"},
            "cursor",
        ),
        (
            "GET",
            "/v1/instagram/post",
            {"url": "https://www.instagram.com/p/SYNTH01/"},
            None,
            {"data"},
            None,
        ),
        (
            "GET",
            "/v2/instagram/post/comments",
            {"url": "https://www.instagram.com/p/SYNTH01/"},
            None,
            {"comment_count", "comments", "cursor"},
            "cursor",
        ),
        (
            "GET",
            "/v2/instagram/media/transcript",
            {"url": "https://www.instagram.com/reel/SYNTH01/"},
            None,
            {"url", "transcripts"},
            None,
        ),
        (
            "GET",
            "/v1/threads/profile",
            {"handle": "acme_threads"},
            None,
            {"pk", "username", "follower_count"},
            None,
        ),
        ("GET", "/v1/threads/search", {"query": "python"}, None, {"posts"}, None),
        (
            "GET",
            "/v1/youtube/channel",
            {"handle": "acme_yt"},
            None,
            {"channelId", "handle", "subscriberCount"},
            None,
        ),
        (
            "GET",
            "/v1/youtube/video",
            {"url": "https://www.youtube.com/watch?v=SYNTH00001"},
            None,
            {"id", "title", "viewCountInt"},
            None,
        ),
        (
            "GET",
            "/v1/youtube/video/transcript",
            {"url": "https://www.youtube.com/watch?v=SYNTH00001"},
            None,
            {"transcript", "transcript_only_text", "captionTracks"},
            None,
        ),
        (
            "GET",
            "/v1/youtube/search",
            {"query": "asyncio"},
            None,
            {"videos", "channels", "playlists", "shorts", "shelves", "lives", "continuationToken"},
            "continuationToken",
        ),
        (
            "GET",
            "/v1/facebook/profile",
            {"url": "https://www.facebook.com/acme"},
            None,
            {"id", "name", "adLibrary", "followerCount"},
            None,
        ),
        (
            "GET",
            "/v1/facebook/events/search",
            {"query": "summit"},
            None,
            {"events", "cursor"},
            "cursor",
        ),
        (
            "GET",
            "/v1/facebook/marketplace/location/search",
            {"query": "San Francisco"},
            None,
            {"locations"},
            None,
        ),
        (
            "GET",
            "/v1/facebook/marketplace/search",
            {"lat": "37.77", "lng": "-122.42"},
            None,
            {"listings", "cursor", "has_next_page"},
            "cursor",
        ),
        (
            "GET",
            "/v1/facebook/adLibrary/search/ads",
            {"query": "acme"},
            None,
            {"searchResults", "searchResultsCount", "cursor"},
            "cursor",
        ),
        (
            "POST",
            "/v1/facebook/adLibrary/search/ads",
            None,
            {"query": "acme", "cursor": "x" * 600 + ":p2"},
            {"searchResults", "searchResultsCount", "cursor"},
            None,
        ),
        (
            "GET",
            "/v1/facebook/adLibrary/company/ads",
            {"companyName": "Acme"},
            None,
            {"results", "cursor"},
            "cursor",
        ),
        (
            "POST",
            "/v1/facebook/adLibrary/company/ads",
            None,
            {"pageId": 12345, "cursor": "cur:fb:p2"},
            {"results", "cursor"},
            None,
        ),
        ("GET", "/v1/pinterest/search", {"query": "desk"}, None, {"pins", "cursor"}, "cursor"),
        (
            "GET",
            "/v1/pinterest/pin",
            {"url": "https://www.pinterest.com/pin/12345/"},
            None,
            {"entityId", "description", "pinner", "imageSpec_orig"},
            None,
        ),
        (
            "GET",
            "/v1/twitch/profile",
            {"handle": "acme_live"},
            None,
            {"id", "handle", "displayName", "isLive", "followers"},
            None,
        ),
        (
            "GET",
            "/v1/spotify/search",
            {"query": "synthwave"},
            None,
            {"albumsV2", "artists", "tracksV2", "chipOrder", "podcasts", "playlists"},
            None,
        ),
        (
            "GET",
            "/v1/snapchat/profile",
            {"handle": "acme_snap"},
            None,
            {"userProfile", "curatedHighlights"},
            None,
        ),
        (
            "GET",
            "/v1/telegram/channel",
            {"handle": "acme_tg"},
            None,
            {"handle", "name", "subscriber_count"},
            None,
        ),
        (
            "GET",
            "/v1/amazon/shop",
            {"url": "https://www.amazon.com/shop/acme"},
            None,
            {"avatar", "isTopCreator", "name", "curations"},
            None,
        ),
        (
            "GET",
            "/v1/linktree",
            {"url": "https://linktr.ee/acme"},
            None,
            {"id", "username", "links"},
            None,
        ),
        (
            "GET",
            "/v1/truthsocial/post",
            {"url": "https://truthsocial.com/@acme/posts/1"},
            None,
            {"id", "text", "content"},
            None,
        ),
        (
            "GET",
            "/v1/twitter/profile",
            {"handle": "acme_x"},
            None,
            {"__typename", "core", "legacy", "rest_id"},
            None,
        ),
        (
            "GET",
            "/v1/twitter/tweet",
            {"url": "https://x.com/acme/status/1"},
            None,
            {"rest_id", "views", "source", "legacy"},
            None,
        ),
        (
            "GET",
            "/v1/tiktok/profile",
            {"user_id": "123456"},
            None,
            {"user", "stats", "statsV2", "itemList"},
            None,
        ),
        (
            "GET",
            "/v2/tiktok/video",
            {"url": "https://www.tiktok.com/@acme/video/1", "get_transcript": "true"},
            None,
            {"aweme_detail", "transcript"},
            None,
        ),
        (
            "GET",
            "/v1/tiktok/shop/search",
            {"query": "earbuds"},
            None,
            {"query", "total_products", "products"},
            None,
        ),
        (
            "GET",
            "/v1/tiktok/ad-library/search",
            {"query": "acme", "region": "DE,FR"},
            None,
            {"source", "ads", "total", "has_more", "cursor"},
            "cursor",
        ),
        (
            "GET",
            "/v1/tiktok/ad-library/search",
            {"advertiser_name": "Acme Corp", "region": "all"},
            None,
            {"source", "ads", "total", "has_more", "cursor"},
            "cursor",
        ),
    ],
)
async def test_platform_wire_shapes_and_cursor_roundtrips(
    client: httpx.AsyncClient,
    sc_keys: dict[str, str],
    method: str,
    path: str,
    params: dict[str, Any] | None,
    json_body: dict[str, Any] | None,
    required_keys: set[str],
    cursor_key: str | None,
) -> None:
    resp = await client.request(
        method, path, params=params, json=json_body, headers=_hdr(sc_keys["a"])
    )
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"].startswith("application/json")
    body = resp.json()
    assert body["success"] is True and body["credits_charged"] == 1
    assert isinstance(body["credits_remaining"], int)
    assert "cached" not in body and "cached_at" not in body
    assert required_keys <= set(body)
    if path == "/v1/reddit/post/comments":
        assert "cursor" not in body
        assert isinstance(body["comments"][0]["replies"], dict)
        assert len(body["comments"][0]["replies"]["items"]) == 1
        assert body["comments"][0]["replies"]["more"] == {"has_more": False}
        if method == "POST":
            assert body["more"] == {"has_more": False, "cursor": None}
    if path == "/v1/twitter/tweet":
        assert "text" not in body
        assert {"id_str", "full_text", "created_at", "favorite_count"} <= set(body["legacy"])
        assert body["legacy"]["id_str"] == body["rest_id"]
    if cursor_key == "more.cursor":
        assert body["more"]["has_more"] is True and body["more"]["cursor"] is not None
        p2_params = {**(params or {}), "cursor": body["more"]["cursor"]}
        page2 = await client.get(path, params=p2_params, headers=_hdr(sc_keys["a"]))
        assert page2.status_code == 200
        p2_body = page2.json()
        assert "cursor" not in p2_body
        assert p2_body["more"] == {"has_more": False, "cursor": None}
    elif cursor_key is not None:
        assert body[cursor_key] is not None
        if method == "GET" and cursor_key != "next_page":
            p2_params = {**(params or {}), cursor_key: body[cursor_key]}
            page2 = await client.get(path, params=p2_params, headers=_hdr(sc_keys["a"]))
            assert page2.status_code == 200
            p2_body = page2.json()
            assert p2_body[cursor_key] is None
            if "has_next_page" in p2_body:
                assert p2_body["has_next_page"] is False
            if "has_more" in p2_body:
                assert p2_body["has_more"] is False


async def test_credit_tiers_0_1_10_15_25_26_empty_and_live_quirks(
    client: httpx.AsyncClient, store: MockStore, sc_keys: dict[str, str]
) -> None:
    hdr = _hdr(sc_keys["a"])
    start = int(store.account("scrapecreators", "sc-team-alpha").remaining or 0)

    # 0 cr: empty Instagram comments (including uppercase URL and include_replies=true)
    ig_empty = await client.get(
        "/v2/instagram/post/comments",
        params={"url": "https://www.instagram.com/p/empty-post/"},
        headers=hdr,
    )
    ig_empty_rep = await client.get(
        "/v2/instagram/post/comments",
        params={"url": "https://www.instagram.com/p/EMPTY-POST/", "include_replies": "true"},
        headers=hdr,
    )
    assert ig_empty.status_code == 200
    assert ig_empty.json()["credits_charged"] == 0 and ig_empty.json()["comments"] == []
    assert ig_empty_rep.status_code == 200
    assert ig_empty_rep.json()["credits_charged"] == 0 and ig_empty_rep.json()["comments"] == []

    # 1 cr: empty Google search & page 11 terminal
    g_empty = await client.get("/v1/google/search", params={"query": "empty"}, headers=hdr)
    assert g_empty.status_code == 200
    assert g_empty.json()["credits_charged"] == 1 and g_empty.json()["results"] == []
    g_p11 = await client.get(
        "/v1/google/search", params={"query": "polyweb", "page": "11"}, headers=hdr
    )
    assert g_p11.status_code == 200 and g_p11.json()["next_page"] is None

    # 10 cr: download_media across IG, TikTok, Truth Social + AI transcript (60s=10, 177s=30)
    ig_dl = await client.get(
        "/v1/instagram/post",
        params={"url": "https://www.instagram.com/p/DL1/", "download_media": "true"},
        headers=hdr,
    )
    tt_dl = await client.get(
        "/v2/tiktok/video",
        params={"url": "https://www.tiktok.com/@a/video/1", "download_media": "true"},
        headers=hdr,
    )
    ts_dl = await client.get(
        "/v1/truthsocial/post",
        params={"url": "https://truthsocial.com/@a/posts/1", "download_media": "true"},
        headers=hdr,
    )
    ai_60 = await client.get(
        "/v2/instagram/media/transcript",
        params={"url": "https://www.instagram.com/reel/A1/", "allow_long_transcription": "true"},
        headers=hdr,
    )
    ai_177 = await client.get(
        "/v2/instagram/media/transcript",
        params={
            "url": "https://www.instagram.com/reel/A2/?dur=177",
            "allow_long_transcription": "true",
        },
        headers=hdr,
    )
    ai_slug = await client.get(
        "/v2/instagram/media/transcript",
        params={
            "url": "https://www.instagram.com/reel/clip-dur121s/",
            "allow_long_transcription": "true",
        },
        headers=hdr,
    )
    assert ig_dl.json()["credits_charged"] == 10 and "downloaded_media_url" in ig_dl.json()
    tt_dl_body = tt_dl.json()
    assert tt_dl_body["credits_charged"] == 10 and "downloaded_media_url" not in tt_dl_body
    assert tt_dl_body["download_media_urls"][0]["type"] == "video"
    assert tt_dl_body["download_media_urls"][0]["cdn_url"].endswith(".mp4")
    assert ts_dl.json()["credits_charged"] == 10 and "downloaded_media_url" in ts_dl.json()
    assert (
        ts_dl.json()["content"].startswith("<p>")
        and ts_dl.json()["text"] in ts_dl.json()["content"]
    )
    assert ai_60.json()["credits_charged"] == 10
    assert ai_177.json()["credits_charged"] == 30
    assert ai_slug.json()["credits_charged"] == 30

    # 15 cr: Instagram comments with replies
    ig_rep = await client.get(
        "/v2/instagram/post/comments",
        params={"url": "https://www.instagram.com/p/SYNTH01/", "include_replies": "true"},
        headers=hdr,
    )
    assert (
        ig_rep.json()["credits_charged"] == 15 and len(ig_rep.json()["comments"][0]["replies"]) == 1
    )

    # 25 cr: Google company ads with details
    g_det = await client.get(
        "/v1/google/company/ads",
        params={"domain": "example.com", "get_ad_details": "true"},
        headers=hdr,
    )
    assert g_det.json()["credits_charged"] == 25 and "variations" in g_det.json()["ads"][0]

    # 26 cr: TikTok audience
    tt_aud = await client.get("/v1/tiktok/user/audience", params={"handle": "acme"}, headers=hdr)
    assert tt_aud.json()["credits_charged"] == 26 and len(tt_aud.json()["audienceLocations"]) == 2

    # Live quirk 1: Snapchat 404 with success: True (0 cr)
    snap_404 = await client.get(
        "/v1/snapchat/profile", params={"handle": "missing_profile"}, headers=hdr
    )
    assert snap_404.status_code == 404
    assert snap_404.json()["success"] is True and snap_404.json()["error"] == "not_found"
    assert snap_404.json()["credits_charged"] == 0

    # Live quirk 1b: Reddit /v1/reddit/post accepts trailing slash (200) and 404s only on sentinel
    rd_slash = await client.get(
        "/v1/reddit/post",
        params={"url": "https://www.reddit.com/r/python/comments/abc/x/"},
        headers=hdr,
    )
    assert rd_slash.status_code == 200 and rd_slash.json()["credits_charged"] == 1
    rd_missing = await client.get(
        "/v1/reddit/post",
        params={"url": "https://www.reddit.com/r/python/comments/missing/x/"},
        headers=hdr,
    )
    assert rd_missing.status_code == 404
    assert rd_missing.json()["message"] == "Post not found"
    assert rd_missing.json()["credits_charged"] == 0

    # Live quirk 2: Nonexistent Twitter profile returns HTTP 200 and charges 1 cr
    tw_missing = await client.get(
        "/v1/twitter/profile", params={"handle": "nonexistent_handle_99"}, headers=hdr
    )
    assert tw_missing.status_code == 200
    assert tw_missing.json()["credits_charged"] == 1 and tw_missing.json()["userId"] is None
    assert tw_missing.json()["message"] == "Account doesn't exist"

    # Charged error inside 2xx (charges 1 cr, success: False; case-insensitive URL sentinel)
    charged_err = await client.get(
        "/v1/instagram/post",
        params={"url": "https://www.instagram.com/p/CHARGED-ERROR-1/"},
        headers=hdr,
    )
    assert charged_err.status_code == 200
    assert charged_err.json()["success"] is False and charged_err.json()["credits_charged"] == 1
    assert charged_err.json()["error"] == "scrape_failed"

    # Verify exact total debited: 0+1+1+10+10+10+10+30+30+15+25+26+0+1+0+1+1 = 171
    assert int(store.account("scrapecreators", "sc-team-alpha").remaining or 0) == start - 171


async def test_atomic_depletion_independent_key_caps_and_both_402_forms(
    client: httpx.AsyncClient, store: MockStore, sc_keys: dict[str, str]
) -> None:
    # Per-key cap (5 credits) rejects 10-credit call with 402 api_key_credit_limit_exceeded
    # while leaving team-alpha's shared balance untouched.
    capped_resp = await client.get(
        "/v1/instagram/post",
        params={"url": "https://www.instagram.com/p/CAP/", "download_media": "true"},
        headers=_hdr(sc_keys["capped"]),
    )
    assert capped_resp.status_code == 402
    assert capped_resp.json()["error"] == "api_key_credit_limit_exceeded"
    assert capped_resp.json()["credits_charged"] == 0
    assert capped_resp.json()["credits_remaining"] == 25000
    sibling_ok = await client.get(
        "/v1/google/search", params={"query": "sibling"}, headers=_hdr(sc_keys["a"])
    )
    assert sibling_ok.status_code == 200 and sibling_ok.json()["credits_remaining"] == 24999

    # Team exhaustion: Team Beta has 5 credits -> 26-credit call fails atomically with 0 debit.
    store.set_credits("scrapecreators", Decimal(5), "sc-team-beta")
    team_402 = await client.get(
        "/v1/tiktok/user/audience", params={"handle": "acme"}, headers=_hdr(sc_keys["c"])
    )
    assert team_402.status_code == 402
    assert team_402.json()["error"] == "insufficient_credits"
    assert team_402.json()["credits_charged"] == 0 and team_402.json()["credits_remaining"] == 5

    # Concurrent race for 1 final credit: exactly 1 wins (200), 4 fail (402).
    store.set_credits("scrapecreators", Decimal(1), "sc-team-beta")
    results = await asyncio.gather(
        *(
            client.get(
                "/v1/google/search", params={"query": f"race-{i}"}, headers=_hdr(sc_keys["c"])
            )
            for i in range(5)
        )
    )
    statuses = sorted(r.status_code for r in results)
    assert statuses == [200, 402, 402, 402, 402]
    assert store.account("scrapecreators", "sc-team-beta").remaining == 0


async def test_clocked_shared_cache_hit_miss_expiry_and_cross_team_sharing(
    tmp_path: Path,
) -> None:
    clock = _Clock(datetime(2026, 12, 15, 8, 30, 0, tzinfo=UTC))
    timed_store = MockStore(tmp_path / "clock.db", now=clock)
    timed_store.seed(discover().values())
    timed_app = MockApplication(timed_store, discover(), rng=random.Random(3))
    key_a = _key(timed_store, "team-a-primary")
    key_c = _key(timed_store, "team-b-primary")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=timed_app), base_url="http://127.0.0.1"
    ) as http:
        # Cold call with cache_max_age=7d -> MISS: charges 1, omits cached/cached_at.
        r1 = await http.get(
            "/v1/instagram/profile",
            params={"handle": "acme_cached", "cache_max_age": "7d"},
            headers=_hdr(key_a),
        )
        assert r1.status_code == 200
        b1 = r1.json()
        assert b1["credits_charged"] == 1 and b1["credits_remaining"] == 24999
        assert "cached" not in b1 and "cached_at" not in b1

        # Cross-team hit by Team Beta within 7d -> 0 credits, Team Beta balance unchanged.
        clock.now += timedelta(days=5)
        r2 = await http.get(
            "/v1/instagram/profile",
            params={"handle": "acme_cached", "cache_max_age": "7d"},
            headers=_hdr(key_c),
        )
        b2 = r2.json()
        assert (
            r2.status_code == 200 and b2["credits_charged"] == 0 and b2["credits_remaining"] == 100
        )
        assert b2["cached"] is True and b2["cached_at"] == "2026-12-15T08:30:00.000Z"

        # At T0+8d: 14d bucket still HITS, then 7d bucket MISSES and refreshes cached_at.
        clock.now += timedelta(days=3)
        r3 = await http.get(
            "/v1/instagram/profile",
            params={"handle": "acme_cached", "cache_max_age": "14d"},
            headers=_hdr(key_c),
        )
        assert r3.json()["credits_charged"] == 0 and r3.json()["cached"] is True

        r4 = await http.get(
            "/v1/instagram/profile",
            params={"handle": "acme_cached", "cache_max_age": "7d"},
            headers=_hdr(key_c),
        )
        b4 = r4.json()
        assert b4["credits_charged"] == 1 and b4["credits_remaining"] == 99
        assert "cached" not in b4 and "cached_at" not in b4

        # Explicit cache-miss / nocache / uncached sentinels never hit cache (even uppercase URLs).
        for slug in ("cache-miss-sub", "NOCACHE-POST", "UNCACHED-POST"):
            for _ in range(2):
                rm = await http.get(
                    "/v1/instagram/post",
                    params={"url": f"https://www.instagram.com/p/{slug}/", "cache_max_age": "7d"},
                    headers=_hdr(key_a),
                )
                assert rm.json()["credits_charged"] == 1 and "cached" not in rm.json()

        # TikTok video get_transcript=false and get_transcript=true keep distinct cache keys.
        tt_url = "https://www.tiktok.com/@acme/video/cache-tx-1"
        tt_no_tx = await http.get(
            "/v2/tiktok/video",
            params={"url": tt_url, "get_transcript": "false", "cache_max_age": "7d"},
            headers=_hdr(key_a),
        )
        tt_with_tx = await http.get(
            "/v2/tiktok/video",
            params={"url": tt_url, "get_transcript": "true", "cache_max_age": "7d"},
            headers=_hdr(key_a),
        )
        tt_with_tx_hit = await http.get(
            "/v2/tiktok/video",
            params={"url": tt_url, "get_transcript": "true", "cache_max_age": "7d"},
            headers=_hdr(key_a),
        )
        assert tt_no_tx.json()["credits_charged"] == 1 and tt_no_tx.json()["transcript"] is None
        assert (
            tt_with_tx.json()["credits_charged"] == 1
            and tt_with_tx.json()["transcript"] == "Transcript."
            and "cached" not in tt_with_tx.json()
        )
        assert (
            tt_with_tx_hit.json()["credits_charged"] == 0
            and tt_with_tx_hit.json()["cached"] is True
            and tt_with_tx_hit.json()["transcript"] == "Transcript."
        )

        # Paginated subreddit cache keys stay distinct from page 1.
        rp1 = await http.get(
            "/v1/reddit/subreddit",
            params={"subreddit": "python", "cache_max_age": "7d"},
            headers=_hdr(key_a),
        )
        rp2 = await http.get(
            "/v1/reddit/subreddit",
            params={"subreddit": "python", "after": rp1.json()["after"], "cache_max_age": "7d"},
            headers=_hdr(key_a),
        )
        assert rp1.json()["credits_charged"] == 1 and rp2.json()["credits_charged"] == 1
        assert rp2.json()["after"] is None


@pytest.mark.parametrize(
    ("method", "path", "params", "raw_body"),
    [
        ("GET", "/v1/google/search", {}, None),
        ("GET", "/v1/google/search", {"query": "x", "page": "0"}, None),
        ("GET", "/v1/google/search", {"query": "x", "page": "12"}, None),
        ("GET", "/v1/google/search", {"query": "x", "page": "abc"}, None),
        ("GET", "/v1/youtube/channel", {}, None),
        ("GET", "/v1/instagram/profile", {"handle": "a", "cache_max_age": "2d"}, None),
        ("GET", "/v1/tiktok/ad-library/search", {}, None),
        ("GET", "/v1/tiktok/ad-library/search", {"query": "a", "advertiser_name": "Acme"}, None),
        ("GET", "/v1/tiktok/ad-library/search", {"query": "a", "region": "US"}, None),
        ("GET", "/v1/facebook/marketplace/search", {"lat": "37.7"}, None),
        ("POST", "/v1/facebook/adLibrary/search/ads", None, b"{bad json"),
        ("POST", "/v1/facebook/adLibrary/search/ads", None, b"[]"),
        ("POST", "/v1/facebook/adLibrary/company/ads", None, b"{}"),
    ],
)
async def test_validation_errors_are_400_and_free(
    client: httpx.AsyncClient,
    store: MockStore,
    sc_keys: dict[str, str],
    method: str,
    path: str,
    params: dict[str, str] | None,
    raw_body: bytes | None,
) -> None:
    headers = {**_hdr(sc_keys["a"]), "content-type": "application/json"}
    resp = await client.request(method, path, params=params, content=raw_body, headers=headers)
    assert resp.status_code == 400
    body = resp.json()
    assert body["success"] is False and body["error"] == "bad_request"
    assert body["errorStatus"] == 400 and body["credits_charged"] == 0
    assert store.account("scrapecreators", "sc-team-alpha").credits_used == 0


async def test_saved_fixtures_cached_error_and_charged_overrides(
    client: httpx.AsyncClient, store: MockStore, sc_keys: dict[str, str]
) -> None:
    hdr = _hdr(sc_keys["a"])
    # Minimal cached fixture (no envelope fields)
    store.save_fixture(
        "scrapecreators",
        "instagram.profile",
        "stale_handle",
        {
            "data": {"user": {"username": "stale_handle"}},
            "cached": True,
            "cached_at": "2020-01-01T00:00:00.000Z",
        },
    )
    cached_fix = await client.get(
        "/v1/instagram/profile", params={"handle": "stale_handle"}, headers=hdr
    )
    assert cached_fix.status_code == 200
    assert cached_fix.json()["credits_charged"] == 0
    assert cached_fix.json()["cached_at"] == "2020-01-01T00:00:00.000Z"
    assert store.account("scrapecreators", "sc-team-alpha").credits_used == 0

    # Full-envelope cached stale-origin fixture (includes success + billing keys) never crashes 500
    store.save_fixture(
        "scrapecreators",
        "instagram.profile",
        "full_stale_handle",
        {
            "success": True,
            "credits_charged": 0,
            "credits_remaining": 100,
            "data": {"user": {"username": "full_stale_handle"}},
            "cached": True,
            "cached_at": "2020-01-01T00:00:00.000Z",
        },
    )
    full_cached = await client.get(
        "/v1/instagram/profile", params={"handle": "full_stale_handle"}, headers=hdr
    )
    assert full_cached.status_code == 200
    assert full_cached.json()["success"] is True
    assert full_cached.json()["credits_charged"] == 0
    assert full_cached.json()["credits_remaining"] == 25000
    assert full_cached.json()["cached_at"] == "2020-01-01T00:00:00.000Z"
    assert store.account("scrapecreators", "sc-team-alpha").credits_used == 0

    # Save a real cached response via save_fixture_from_log (CLI --from-log path) and replay
    warm = await client.get(
        "/v1/instagram/profile",
        params={"handle": "fromlog_handle", "cache_max_age": "7d"},
        headers=hdr,
    )
    hit = await client.get(
        "/v1/instagram/profile",
        params={"handle": "fromlog_handle", "cache_max_age": "7d"},
        headers=hdr,
    )
    assert warm.status_code == 200 and hit.json()["cached"] is True
    cached_log_id = store.log_tail("scrapecreators")[-1].id
    store.save_fixture_from_log(cached_log_id)
    replayed = await client.get(
        "/v1/instagram/profile", params={"handle": "fromlog_handle"}, headers=hdr
    )
    assert replayed.status_code == 200
    assert replayed.json()["cached"] is True and replayed.json()["credits_charged"] == 0
    assert replayed.json()["credits_remaining"] == 24999
    assert store.account("scrapecreators", "sc-team-alpha").credits_used == 1

    store.save_fixture(
        "scrapecreators",
        "google.search",
        "fixture error",
        {"success": False, "credits_charged": 0, "error": "upstream_error", "errorStatus": 502},
        status=502,
    )
    err_fix = await client.get("/v1/google/search", params={"query": "fixture error"}, headers=hdr)
    assert (
        err_fix.status_code == 502
        and store.account("scrapecreators", "sc-team-alpha").credits_used == 1
    )

    # Minimal payload fixture injects success + credits_charged
    store.save_fixture(
        "scrapecreators",
        "google.search",
        "custom body",
        {"results": [{"title": "Saved", "url": "https://example.com", "description": "d"}]},
    )
    ok_fix = await client.get("/v1/google/search", params={"query": "custom body"}, headers=hdr)
    assert ok_fix.status_code == 200 and ok_fix.json()["credits_charged"] == 1
    assert ok_fix.json()["results"][0]["title"] == "Saved"

    # Full-envelope F10 fixture explicitly omitting credits_charged preserves absence while debiting
    store.save_fixture(
        "scrapecreators",
        "google.search",
        "f10 absent charge",
        {
            "success": True,
            "results": [{"title": "NoCharge", "url": "https://example.com", "description": "d"}],
        },
    )
    f10_fix = await client.get(
        "/v1/google/search", params={"query": "f10 absent charge"}, headers=hdr
    )
    assert f10_fix.status_code == 200
    assert "credits_charged" not in f10_fix.json()
    assert f10_fix.json()["credits_remaining"] == 24997
    assert store.account("scrapecreators", "sc-team-alpha").credits_used == 3


async def test_faults_retry_after_malformed_delay_and_post_send_disconnect(
    client: httpx.AsyncClient, store: MockStore, sc_keys: dict[str, str]
) -> None:
    hdr = _hdr(sc_keys["a"])

    # 429, 503 default & explicit Retry-After, 500 with Retry-After, and both 402 fault scopes
    for spec, exp_status, exp_err, exp_ra in (
        (
            FaultSpec(kind=FaultKind.RATE_LIMIT, params=FaultParams(retry_after=15)),
            429,
            "rate_limited",
            "15",
        ),
        (
            FaultSpec(kind=FaultKind.OUTAGE, params=FaultParams(status=503)),
            503,
            "service_unavailable",
            "5",
        ),
        (
            FaultSpec(kind=FaultKind.OUTAGE, params=FaultParams(status=503, retry_after=12)),
            503,
            "service_unavailable",
            "12",
        ),
        (
            FaultSpec(kind=FaultKind.HTTP_ERROR, params=FaultParams(status=500, retry_after=7)),
            500,
            "internal_error",
            "7",
        ),
        (
            FaultSpec(kind=FaultKind.QUOTA_EXHAUSTED, params=FaultParams(scope="key")),
            402,
            "api_key_credit_limit_exceeded",
            None,
        ),
        (
            FaultSpec(kind=FaultKind.QUOTA_EXHAUSTED, params=FaultParams(scope="account")),
            402,
            "insufficient_credits",
            None,
        ),
    ):
        store.clear_faults()
        store.add_fault(spec.model_copy(update={"provider": "scrapecreators"}))
        r = await client.get("/v1/google/search", params={"query": "fault"}, headers=hdr)
        assert r.status_code == exp_status
        assert r.json()["error"] == exp_err and r.json()["credits_charged"] == 0
        if exp_ra is not None:
            assert r.headers["retry-after"] == exp_ra
    assert store.account("scrapecreators", "sc-team-alpha").credits_used == 0

    # Malformed missing_field drops primary field on data, tweet, pin, and credit-balance routes
    store.clear_faults()
    store.add_fault(
        FaultSpec(
            provider="scrapecreators",
            kind=FaultKind.MALFORMED,
            params=FaultParams(variant="missing_field"),
        )
    )
    dmg_search = await client.get("/v1/google/search", params={"query": "dmg"}, headers=hdr)
    dmg_tweet = await client.get(
        "/v1/twitter/tweet", params={"url": "https://x.com/acme/status/99"}, headers=hdr
    )
    dmg_pin = await client.get(
        "/v1/pinterest/pin", params={"url": "https://www.pinterest.com/pin/99/"}, headers=hdr
    )
    dmg_bal = await client.get("/v1/account/credit-balance", headers=hdr)
    assert "results" not in dmg_search.json() and "credits_charged" in dmg_search.json()
    assert "legacy" not in dmg_tweet.json() and "rest_id" in dmg_tweet.json()
    assert "entityId" not in dmg_pin.json() and "description" in dmg_pin.json()
    assert "creditCount" not in json.loads(dmg_bal.text)

    # Delayed reply (latency fault)
    store.clear_faults()
    store.set_latency("scrapecreators", 50.0)
    t0 = time.perf_counter()
    slow = await client.get("/v1/google/search", params={"query": "slow"}, headers=hdr)
    assert slow.status_code == 200 and time.perf_counter() - t0 >= 0.04

    # Pre-send connection_drop: aborts with 0 credits debited
    before_pre = int(store.account("scrapecreators", "sc-team-alpha").remaining or 0)
    store.clear_faults()
    store.add_fault(FaultSpec(provider="scrapecreators", kind=FaultKind.CONNECTION_DROP))
    with pytest.raises(ConnectionAbortedError):
        await client.get("/v1/google/search", params={"query": "pre-drop"}, headers=hdr)
    assert int(store.account("scrapecreators", "sc-team-alpha").remaining or 0) == before_pre

    # Post-send connection_drop: bills 1 credit on upstream BEFORE aborting connection
    store.clear_faults()
    store.add_fault(
        FaultSpec(
            provider="scrapecreators",
            kind=FaultKind.CONNECTION_DROP,
            params=FaultParams(scope="post_send"),
        )
    )
    with pytest.raises(ConnectionAbortedError):
        await client.get("/v1/google/search", params={"query": "post-drop"}, headers=hdr)
    assert int(store.account("scrapecreators", "sc-team-alpha").remaining or 0) == before_pre - 1

    # Post-send timeout: holds then aborts AFTER billing 1 credit
    store.clear_faults()
    store.add_fault(
        FaultSpec(
            provider="scrapecreators",
            kind=FaultKind.TIMEOUT,
            params=FaultParams(seconds=0.05, scope="post_send"),
        )
    )
    t1 = time.perf_counter()
    with pytest.raises(ConnectionAbortedError):
        await client.get("/v1/google/search", params={"query": "post-timeout"}, headers=hdr)
    assert time.perf_counter() - t1 >= 0.04
    assert int(store.account("scrapecreators", "sc-team-alpha").remaining or 0) == before_pre - 2

    counters = (await client.get("/_mock/scrapecreators/counters")).json()
    assert counters["by_status"]["dropped"] == 3
    # Most-used-routes handles dropped requests (response_body=None) cleanly.
    store.clear_faults()
    top_after_drop = await client.get("/v1/account/get-most-used-routes", headers=hdr)
    assert top_after_drop.status_code == 200


def test_error_fallback_nonstandard_status_and_drop_required_field_default() -> None:
    plugin = discover()["scrapecreators"]
    resp = plugin.error(
        ErrorKind.SERVER_ERROR,
        ErrorContext(operation="google.search", status=599, retry_after_header=False),
    )
    assert resp.status == 599 and resp.headers == {}
    dummy = Request({"type": "http", "headers": []})
    assert plugin.not_found(dummy, 599).body["message"] == "Not Found"
    assert plugin.drop_required_field("unknown.op", {"a": 1}) == {}


async def test_facebook_item_and_spotify_track_fetch_fixtures(
    client: httpx.AsyncClient, sc_keys: dict[str, str]
) -> None:
    hdr = _hdr(sc_keys["a"])
    fb_post = await client.get(
        "/v1/facebook/post",
        params={"url": "https://www.facebook.com/acme/posts/123", "get_transcript": "true"},
        headers=hdr,
    )
    assert fb_post.status_code == 200 and fb_post.json()["transcript"]
    fb_ev = await client.get(
        "/v1/facebook/events",
        params={"url": "https://www.facebook.com/events/explore/miami/123"},
        headers=hdr,
    )
    assert fb_ev.status_code == 200 and len(fb_ev.json()["events"]) == 2
    fb_mkt = await client.get(
        "/v1/facebook/marketplace/item",
        params={"url": "https://www.facebook.com/marketplace/item/555"},
        headers=hdr,
    )
    assert fb_mkt.status_code == 200 and fb_mkt.json()["id"] == "555"
    fb_ad = await client.get(
        "/v1/facebook/adLibrary/ad",
        params={"url": "https://www.facebook.com/ads/library/?id=777", "get_transcript": "true"},
        headers=hdr,
    )
    assert fb_ad.status_code == 200 and fb_ad.json()["transcript"]
    sp_track = await client.get(
        "/v1/spotify/track",
        params={"url": "https://open.spotify.com/track/trk42"},
        headers=hdr,
    )
    assert sp_track.status_code == 200 and sp_track.json()["id"] == "trk42"


@pytest.mark.parametrize(
    ("path", "params", "required_keys", "cursor_field"),
    [
        (
            "/v1/google/adLibrary/advertisers/search",
            {"query": "acme"},
            {"advertisers", "websites"},
            None,
        ),
        (
            "/v1/linkedin/ads/search",
            {"keyword": "cloud"},
            {"ads", "paginationToken", "isLastPage", "totalAds"},
            "paginationToken",
        ),
        (
            "/v1/reddit/subreddit/search",
            {"subreddit": "python", "query": "async"},
            {"posts", "comments", "media", "cursor"},
            "cursor",
        ),
        (
            "/v1/instagram/search",
            {"query": "acme"},
            {"query", "users", "places", "hashtags", "keywords"},
            None,
        ),
        (
            "/v1/instagram/search/popular",
            {"query": "tech"},
            {"query", "posts", "cursor", "has_more"},
            "cursor",
        ),
        (
            "/v1/instagram/search/hashtag",
            {"hashtag": "python"},
            {"hashtag", "posts", "cursor"},
            "cursor",
        ),
        ("/v2/instagram/reels/search", {"query": "coffee"}, {"reels", "next_page"}, "next_page"),
        ("/v1/threads/search/users", {"query": "acme"}, {"users"}, None),
        (
            "/v1/youtube/channel/search",
            {"handle": "acme", "query": "mcp"},
            {"videos", "continuationToken"},
            "continuationToken",
        ),
        (
            "/v1/youtube/search/hashtag",
            {"hashtag": "coding"},
            {"videos", "continuationToken"},
            "continuationToken",
        ),
        ("/v1/youtube/search/typeahead", {"query": "python"}, {"data"}, None),
        (
            "/v1/facebook/search/videos",
            {"query": "demo"},
            {"query", "videos", "cursor", "has_more"},
            "cursor",
        ),
        (
            "/v1/facebook/adLibrary/search/companies",
            {"query": "acme"},
            {"searchResults"},
            None,
        ),
        ("/v1/apple-music/search", {"query": "synth", "type": "song"}, {"data"}, None),
        ("/v1/rumble/search", {"query": "news"}, {"videos", "cursor"}, "cursor"),
        ("/v1/flickr/search", {"query": "sunset"}, {"posts", "cursor", "has_more"}, "cursor"),
        (
            "/v1/cosmos/search",
            {"query": "design"},
            {"items", "cursor", "has_more", "result_count"},
            "cursor",
        ),
        ("/v1/twitter/search/posts", {"query": "polyweb"}, {"query", "posts", "cursor"}, "cursor"),
        (
            "/v1/tiktok/search/keyword",
            {"query": "coffee"},
            {"search_item_list", "cursor"},
            "cursor",
        ),
        ("/v1/tiktok/search/top", {"query": "coffee"}, {"items", "cursor"}, "cursor"),
        ("/v1/tiktok/search/hashtag", {"hashtag": "coding"}, {"aweme_list", "cursor"}, "cursor"),
        ("/v1/tiktok/search/users", {"query": "chef"}, {"users", "cursor"}, "cursor"),
        ("/v1/tiktok/search/suggestions", {"query": "coffee"}, {"suggestions"}, None),
    ],
)
async def test_extended_search_discovery_fixtures_and_pagination(
    client: httpx.AsyncClient,
    sc_keys: dict[str, str],
    path: str,
    params: dict[str, str],
    required_keys: set[str],
    cursor_field: str | None,
) -> None:
    hdr = _hdr(sc_keys["a"])
    r1 = await client.get(path, params=params, headers=hdr)
    assert r1.status_code == 200, r1.text
    b1 = r1.json()
    assert b1["success"] is True and b1["credits_charged"] == 1
    assert required_keys <= set(b1)
    if cursor_field == "next_page":
        assert b1["next_page"] == 2
        r11 = await client.get(path, params={**params, "page": "11"}, headers=hdr)
        assert r11.status_code == 200 and r11.json()["next_page"] is None
        r12 = await client.get(path, params={**params, "page": "12"}, headers=hdr)
        assert r12.status_code == 400
    elif cursor_field is not None:
        cur = b1[cursor_field]
        assert cur is not None
        r2 = await client.get(path, params={**params, cursor_field: str(cur)}, headers=hdr)
        assert r2.status_code == 200 and r2.json()[cursor_field] is None
        if "isLastPage" in r2.json():
            assert r2.json()["isLastPage"] is True
        if "has_more" in r2.json():
            if path.startswith("/v1/tiktok/"):
                assert b1["has_more"] == 1 and type(b1["has_more"]) is int
                assert r2.json()["has_more"] == 0 and type(r2.json()["has_more"]) is int
            else:
                assert r2.json()["has_more"] is False
