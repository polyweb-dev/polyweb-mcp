"""Unit tests for ScrapeCreators Fetch URL dispatch and document normalization."""

from __future__ import annotations

import json
import time
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from polyweb.adapters._scrapecreators_fetch_dispatch import build_scrapecreators_fetch_request
from polyweb.adapters._scrapecreators_fetch_normalize import (
    extract_next_cursor,
    normalize_scrapecreators_fetch_response,
    resolve_canonical_fetch_url,
)
from polyweb.adapters._scrapecreators_support import (
    MAX_METADATA_BYTES,
    SCRAPECREATORS_BASE_URL,
    ScrapeCreatorsNotFoundError,
    ScrapeCreatorsPayloadError,
    bound_public_metadata,
    build_wire_request,
    clean_public_text,
    encode_wire_body_value,
    encode_wire_query_value,
    format_duration_ms,
    safe_public_http_url,
)
from polyweb.adapters.registry import adapter_factory
from polyweb.adapters.scrapecreators import ScrapeCreatorsAdapter
from polyweb.configuration.provider_config import get_provider_configs
from polyweb.models.contracts import FetchRequest
from polyweb.models.provider_names import ProviderName
from polyweb.models.scrapecreators import (
    ROUTE_BY_ID,
    SCRAPECREATORS_POST_FALLBACK_THRESHOLD_BYTES,
)
from polyweb.models.scrapecreators.descriptor import CursorSpec

FIXED_NOW = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)


def _req(url: str, opts: dict[str, Any] | None = None, **extra: Any) -> FetchRequest:
    data: dict[str, Any] = {"url": url, **extra}
    if opts is not None:
        data["providerOptions"] = {"scrapecreators": opts}
    return FetchRequest.model_validate(data)


@pytest.mark.parametrize(
    ("url", "opts", "exp_path", "exp_params", "exp_credits"),
    [
        # LinkedIn
        (
            "https://www.linkedin.com/in/alice?utm_source=x#top",
            {},
            "/v1/linkedin/profile",
            {"url": "https://www.linkedin.com/in/alice"},
            1,
        ),
        (
            "https://www.linkedin.com/company/acme",
            {"resource": "company_posts", "page": 2},
            "/v1/linkedin/company/posts",
            {"url": "https://www.linkedin.com/company/acme", "page": "2"},
            1,
        ),
        (
            "https://www.linkedin.com/posts/acme_123",
            {"resource": "transcript"},
            "/v1/linkedin/post/transcript",
            {"url": "https://www.linkedin.com/posts/acme_123"},
            1,
        ),
        # Reddit
        (
            "https://www.reddit.com/r/python",
            {"sort_by": "top", "timeframe": "week", "trim": True, "cursor": "t3_abc"},
            "/v1/reddit/subreddit",
            {
                "subreddit": "python",
                "sort": "top",
                "timeframe": "week",
                "trim": "true",
                "after": "t3_abc",
            },
            1,
        ),
        (
            "https://www.reddit.com/r/python/comments/abc/title/",
            {},
            "/v1/reddit/post",
            {"url": "https://www.reddit.com/r/python/comments/abc/title"},
            1,
        ),
        (
            "https://www.reddit.com/r/python/comments/abc/title/",
            {"resource": "comments", "sort_by": "confidence", "trim": False},
            "/v1/reddit/post/comments",
            {
                "url": "https://www.reddit.com/r/python/comments/abc/title/",
                "sort": "confidence",
                "trim": "false",
            },
            1,
        ),
        (
            "https://www.reddit.com/r/python/about",
            {"resource": "subreddit_details"},
            "/v1/reddit/subreddit/details",
            {"url": "https://www.reddit.com/r/python/about"},
            1,
        ),
        # Instagram
        (
            "https://www.instagram.com/acme/",
            {"trim": True, "cache_max_age": "7d"},
            "/v1/instagram/profile",
            {"handle": "acme", "trim": "true", "cache_max_age": "7d"},
            1,
        ),
        (
            "https://www.instagram.com/acme/",
            {"resource": "basic_profile", "user_id": "42"},
            "/v1/instagram/basic-profile",
            {"userId": "42"},
            1,
        ),
        (
            "https://www.instagram.com/p/SHORT1/",
            {"resource": "comments", "include_replies": True},
            "/v2/instagram/post/comments",
            {"url": "https://www.instagram.com/p/SHORT1/", "include_replies": "true"},
            15,
        ),
        (
            "https://www.instagram.com/p/SHORT1/",
            {"download_media": True},
            "/v1/instagram/post",
            {"url": "https://www.instagram.com/p/SHORT1/", "download_media": "true"},
            10,
        ),
        (
            "https://www.instagram.com/reels/audio/98765/",
            {},
            "/v1/instagram/audio/reels",
            {"audio_id": "98765"},
            1,
        ),
        (
            "https://www.instagram.com/stories/highlights/555/",
            {},
            "/v1/instagram/user/highlight/detail",
            {"id": "555"},
            1,
        ),
        (
            "https://www.instagram.com/reels/",
            {},
            "/v1/instagram/reels/trending",
            {},
            1,
        ),
        # YouTube (channel aliases, video, playlist, transcript, string-bool includeExtras)
        (
            "https://www.youtube.com/@acme",
            {},
            "/v1/youtube/channel",
            {"url": "https://www.youtube.com/@acme"},
            1,
        ),
        (
            "https://www.youtube.com/",
            {"resource": "channel", "channel_id": "UC123"},
            "/v1/youtube/channel",
            {"channelId": "UC123"},
            1,
        ),
        (
            "https://www.youtube.com/channel/UC123/videos",
            {"resource": "videos", "include_extras": True, "sort_by": "popular"},
            "/v1/youtube/channel-videos",
            {"channelId": "UC123", "sort": "popular", "includeExtras": "true"},
            1,
        ),
        (
            "https://www.youtube.com/@acme/videos",
            {"resource": "videos", "include_extras": False},
            "/v1/youtube/channel-videos",
            {"handle": "acme", "includeExtras": "false"},
            1,
        ),
        (
            "https://www.youtube.com/c/acme/shorts",
            {"resource": "shorts"},
            "/v1/youtube/channel/shorts",
            {"handle": "acme"},
            1,
        ),
        (
            "https://www.youtube.com/playlist?list=PL123&utm_medium=web",
            {},
            "/v1/youtube/playlist",
            {"playlist_id": "PL123"},
            1,
        ),
        (
            "https://youtu.be/vid99",
            {"resource": "transcript", "language": "en", "original_audio": True},
            "/v1/youtube/video/transcript",
            {"url": "https://youtu.be/vid99", "language": "en", "original_audio": "true"},
            1,
        ),
        # Facebook (profile string-booleans, post, events, marketplace, ad, comment_replies)
        (
            "https://www.facebook.com/acme",
            {"get_business_hours": True, "include_gated_profile": False},
            "/v1/facebook/profile",
            {
                "url": "https://www.facebook.com/acme",
                "get_business_hours": "true",
                "include_gated_profile": "false",
            },
            1,
        ),
        (
            "https://www.facebook.com/acme/posts/123",
            {"get_transcript": True},
            "/v1/facebook/post",
            {"url": "https://www.facebook.com/acme/posts/123", "get_transcript": "true"},
            1,
        ),
        (
            "https://www.facebook.com/events/explore/miami/456",
            {"time_window": "this_week"},
            "/v1/facebook/events",
            {"url": "https://www.facebook.com/events/explore/miami/456", "time": "this_week"},
            1,
        ),
        (
            "https://www.facebook.com/marketplace/item/789",
            {},
            "/v1/facebook/marketplace/item",
            {"url": "https://www.facebook.com/marketplace/item/789"},
            1,
        ),
        (
            "https://www.facebook.com/ads/library/?id=999",
            {},
            "/v1/facebook/adLibrary/ad",
            {"url": "https://www.facebook.com/ads/library/?id=999"},
            1,
        ),
        (
            "https://www.facebook.com/acme/reels/",
            {"resource": "reels"},
            "/v1/facebook/profile/reels",
            {"url": "https://www.facebook.com/acme/reels/"},
            1,
        ),
        (
            "https://www.facebook.com/acme/posts/123",
            {"resource": "comment_replies", "feedback_id": "f1", "expansion_token": "e1"},
            "/v1/facebook/post/comment/replies",
            {"feedback_id": "f1", "expansion_token": "e1"},
            1,
        ),
        # Explicit handle normalization strips leading '@'
        (
            "https://www.youtube.com/",
            {"resource": "channel", "handle": "@acme"},
            "/v1/youtube/channel",
            {"handle": "acme"},
            1,
        ),
        # TikTok (profile, video, transcript string-bool, song clipId, ad_id, user_live, audience)
        (
            "https://www.tiktok.com/@acme",
            {"resource": "audience"},
            "/v1/tiktok/user/audience",
            {"handle": "acme"},
            26,
        ),
        (
            "https://www.tiktok.com/@acme/video/123",
            {"resource": "transcript", "use_ai_as_fallback": True},
            "/v1/tiktok/video/transcript",
            {"url": "https://www.tiktok.com/@acme/video/123", "use_ai_as_fallback": "true"},
            1,
        ),
        (
            "https://www.tiktok.com/@acme",
            {"resource": "videos", "include_pinned": False},
            "/v3/tiktok/profile/videos",
            {"handle": "acme", "include_pinned": "false"},
            1,
        ),
        (
            "https://www.tiktok.com/@otheruser",
            {"resource": "videos", "user_id": "u42", "include_pinned": False},
            "/v3/tiktok/profile/videos",
            {"user_id": "u42", "include_pinned": "false"},
            1,
        ),
        (
            "https://www.tiktok.com/@acme/live",
            {},
            "/v1/tiktok/user/live",
            {"handle": "acme"},
            1,
        ),
        (
            "https://www.tiktok.com/music/Demo-Track-7370375686554782506",
            {},
            "/v1/tiktok/song",
            {"clipId": "7370375686554782506"},
            1,
        ),
        (
            "https://library.tiktok.com/ads/detail/?ad_id=777111",
            {},
            "/v1/tiktok/ad-library/ad",
            {"ad_id": "777111"},
            1,
        ),
        (
            "https://ads.tiktok.com/ads/detail/888222",
            {},
            "/v1/tiktok/ad-library/ad",
            {"ad_id": "888222"},
            1,
        ),
        # X/Twitter, Threads, Bluesky, Truth Social
        (
            "https://x.com/alice",
            None,
            "/v1/twitter/profile",
            {"handle": "alice"},
            1,
        ),
        (
            "https://www.threads.net/alice",
            {},
            "/v1/threads/profile",
            {"handle": "alice"},
            1,
        ),
        (
            "https://www.threads.com/@alice",
            {"resource": "posts", "trim": True},
            "/v1/threads/user/posts",
            {"handle": "alice", "trim": "true"},
            1,
        ),
        (
            "https://bsky.app/profile/alice.bsky.social",
            {},
            "/v1/bluesky/profile",
            {"handle": "alice.bsky.social"},
            1,
        ),
        (
            "https://truthsocial.com/@alice",
            {},
            "/v1/truthsocial/profile",
            {"handle": "alice"},
            1,
        ),
        # Snapchat, Telegram, Twitch, Kick, Pinterest, GitHub, Spotify, Apple Music, SoundCloud,
        # Cosmos, Flickr, Kwai, Rumble, Amazon Shop, Google Ad, Link-in-Bio
        (
            "https://www.snapchat.com/add/alice",
            {},
            "/v1/snapchat/profile",
            {"handle": "alice"},
            1,
        ),
        (
            "https://story.snapchat.com/s/alice",
            {},
            "/v1/snapchat/profile",
            {"handle": "alice"},
            1,
        ),
        (
            "https://www.snapchat.com/@alice",
            {},
            "/v1/snapchat/profile",
            {"handle": "alice"},
            1,
        ),
        (
            "https://t.me/s/acme_news",
            {},
            "/v1/telegram/channel",
            {"handle": "acme_news"},
            1,
        ),
        (
            "https://t.me/acme_news",
            {"resource": "posts"},
            "/v1/telegram/channel/posts",
            {"handle": "acme_news"},
            1,
        ),
        (
            "https://www.twitch.tv/acme/videos",
            {"resource": "videos", "filter_by": "ARCHIVE"},
            "/v1/twitch/user/videos",
            {"handle": "acme", "filter_by": "ARCHIVE"},
            1,
        ),
        (
            "https://www.pinterest.com/alice/_created/",
            {"resource": "pins", "feed": "created"},
            "/v1/pinterest/user/pins",
            {"handle": "alice", "feed": "created"},
            1,
        ),
        (
            "https://github.com/octocat",
            {"resource": "pull_requests", "since": "2026-01-01"},
            "/v1/github/user/pull-requests",
            {"handle": "octocat", "since": "2026-01-01"},
            1,
        ),
        (
            "https://github.com/octocat/hello-world",
            {},
            "/v1/github/repository",
            {"url": "https://github.com/octocat/hello-world"},
            1,
        ),
        (
            "https://open.spotify.com/track/trk42",
            {},
            "/v1/spotify/track",
            {"url": "https://open.spotify.com/track/trk42"},
            1,
        ),
        (
            "https://open.spotify.com/",
            {"resource": "track", "item_id": "trk42"},
            "/v1/spotify/track",
            {"id": "trk42"},
            1,
        ),
        (
            "https://music.apple.com/us/song/hit/1",
            {},
            "/v1/apple-music/track",
            {"url": "https://music.apple.com/us/song/hit/1"},
            1,
        ),
        (
            "https://soundcloud.com/acme/tracks",
            {"resource": "artist_tracks"},
            "/v1/soundcloud/artist/tracks",
            {"url": "https://soundcloud.com/acme/tracks"},
            1,
        ),
        (
            "https://www.cosmos.so/alice/elements",
            {"resource": "posts"},
            "/v1/cosmos/user/posts",
            {"handle": "alice"},
            1,
        ),
        (
            "https://www.flickr.com/photos/alice",
            {"resource": "posts"},
            "/v1/flickr/user/posts",
            {"url": "https://www.flickr.com/photos/alice"},
            1,
        ),
        (
            "https://www.kwai.com/@acme",
            {"resource": "posts", "count": 10},
            "/v1/kwai/user/posts",
            {"url": "https://www.kwai.com/@acme", "count": "10"},
            1,
        ),
        (
            "https://rumble.com/v123-demo.html",
            {},
            "/v1/rumble/video",
            {"url": "https://rumble.com/v123-demo.html"},
            1,
        ),
        (
            "https://www.amazon.com/shop/acme",
            {},
            "/v1/amazon/shop",
            {"url": "https://www.amazon.com/shop/acme"},
            1,
        ),
        (
            "https://adstransparency.google.com/advertiser/AR1/creative/CR1",
            {},
            "/v1/google/ad",
            {"url": "https://adstransparency.google.com/advertiser/AR1/creative/CR1"},
            1,
        ),
        (
            "https://linktr.ee/acme",
            {},
            "/v1/linktree",
            {"url": "https://linktr.ee/acme"},
            1,
        ),
        (
            "https://komi.io/acme",
            {},
            "/v1/komi",
            {"url": "https://komi.io/acme"},
            1,
        ),
        (
            "https://kick.com/acme",
            {"resource": "live"},
            "/v1/kick/livestream",
            {"url": "https://kick.com/acme"},
            1,
        ),
    ],
)
def test_fetch_dispatch_covers_all_families_and_wire_serialization(
    url: str,
    opts: dict[str, Any] | None,
    exp_path: str,
    exp_params: dict[str, str],
    exp_credits: int,
) -> None:
    wire = build_scrapecreators_fetch_request(_req(url, opts))
    assert wire.method == "GET"
    assert wire.url == f"{SCRAPECREATORS_BASE_URL}{exp_path}"
    assert dict(wire.query_params) == exp_params
    assert wire.json_body is None
    assert wire.max_credits == exp_credits
    assert wire.full_url().startswith(f"{SCRAPECREATORS_BASE_URL}{exp_path}")


@pytest.mark.parametrize(
    ("url", "opts", "match"),
    [
        # Ambiguous profile vs post paths across platforms
        ("https://www.instagram.com/p/ABC/", {"resource": "posts"}, r"Instagram profile/feed"),
        ("https://www.instagram.com/acme/", {"resource": "comments"}, r"does not match 'post'"),
        ("https://www.instagram.com/acme/", {"resource": "transcript"}, r"does not match 'post'"),
        ("https://x.com/alice/status/123", {"resource": "posts"}, r"status URL"),
        ("https://x.com/alice", {"resource": "transcript"}, r"does not match 'post'"),
        ("https://www.youtube.com/watch?v=abc", {"resource": "videos"}, r"YouTube channel feed"),
        ("https://www.youtube.com/@acme", {"resource": "transcript"}, r"does not match 'video'"),
        (
            "https://www.reddit.com/r/python/comments/1/t/",
            {"resource": "subreddit"},
            r"does not match canonical target|Reddit post",
        ),
        ("https://www.reddit.com/r/python", {"resource": "comments"}, r"does not match 'post'"),
        ("https://www.tiktok.com/@acme/video/123", {"resource": "videos"}, r"TikTok item/live"),
        ("https://www.tiktok.com/@acme/live", {"resource": "videos"}, r"TikTok item/live"),
        ("https://www.tiktok.com/@acme", {"resource": "transcript"}, r"does not match 'video'"),
        ("https://www.linkedin.com/in/alice", {"resource": "company_posts"}, r"/company/"),
        ("https://github.com/octocat/repo", {"resource": "pull_requests"}, r"GitHub user URL"),
        ("https://github.com/octocat/repo", {"resource": "repositories"}, r"GitHub user URL"),
        ("https://bsky.app/profile/alice/post/1", {"resource": "posts"}, r"Bluesky post URL"),
        ("https://t.me/acme/42", {"resource": "posts"}, r"Telegram post URL"),
        ("https://www.twitch.tv/acme/clip/slug", {"resource": "videos"}, r"Twitch clip URL"),
        ("https://www.pinterest.com/alice/my-board/", {"resource": "pins"}, r"Pinterest board"),
        ("https://www.cosmos.so/alice/my-cluster", {"resource": "posts"}, r"Cosmos cluster"),
        ("https://www.facebook.com/groups/123", {"resource": "posts"}, r"Facebook page/profile"),
        (
            "https://www.facebook.com/acme/posts/123",
            {"resource": "posts"},
            r"Facebook page/profile",
        ),
        (
            "https://www.facebook.com/acme/unknown_tab",
            {"resource": "posts"},
            r"Facebook page/profile",
        ),
        ("https://www.youtube.com/", {"resource": "channel", "handle": "@"}, r"extract handle"),
        ("https://www.flickr.com/photos/alice/999", {"resource": "posts"}, r"/photos/\{handle\}"),
        ("https://soundcloud.com/acme/my-track", {"resource": "artist_tracks"}, r"tracks"),
        ("https://www.tiktok.com/music/no-digits-here", {}, r"numeric clipId"),
        ("https://www.threads.net/@alice/post/123", {"resource": "posts"}, r"post URL"),
        ("https://truthsocial.com/@alice/posts/123", {"resource": "posts"}, r"post URL"),
        (
            "https://www.reddit.com/r/python/comments/1/t/",
            {"resource": "subreddit_details"},
            r"/r/",
        ),
        (
            "https://www.reddit.com/r/python/COMMENTS/123/slug/",
            {"resource": "subreddit_details"},
            r"/r/",
        ),
    ],
)
def test_fetch_dispatch_rejects_ambiguous_profile_post_paths(
    url: str, opts: dict[str, Any], match: str
) -> None:
    with pytest.raises(ValueError, match=match):
        build_scrapecreators_fetch_request(_req(url, opts))


def test_fetch_dispatch_rejects_malformed_urls_and_unsupported_flags() -> None:
    # Unsupported FetchRequest flags fail closed both on FetchRequest and direct dispatch
    for flag_kwargs, match in (
        ({"zero_data_retention": True}, "zero_data_retention"),
        ({"url_count": 2}, "single URL"),
        ({"pdf_pages": 3}, "pdf_pages"),
        ({"json_extract": True}, "json_extract"),
        ({"enhanced": True}, "enhanced"),
    ):
        with pytest.raises(ValidationError, match=match):
            _req("https://x.com/alice", {}, **flag_kwargs)
        # Even without providerOptions.scrapecreators, direct dispatch rejects them
        plain = _req("https://x.com/alice", None, **flag_kwargs)
        with pytest.raises(ValueError, match=match):
            build_scrapecreators_fetch_request(plain)

    # Raw URL bypasses fail even when providerOptions is omitted
    plain_ok = _req("https://x.com/alice", None)
    for bad_raw in (
        "https://user:pass@x.com/alice",
        "https://@x.com/alice",
        "http://x.com/alice",
        "https://x.com:8443/alice",
        "https://x.com/a%2fb",
        "https://x.com/a/../alice",
        "https://x.com\\alice",
        "https://x.com.evil.example/alice",
    ):
        with pytest.raises(ValueError):
            build_scrapecreators_fetch_request(plain_ok, raw_url=bad_raw)

    # Deferred and internal routes cannot be dispatched through build_wire_request
    for rid in ("creator_tools.find_social_profiles", "account.credit_balance"):
        with pytest.raises(ValueError, match="cannot be dispatched publicly"):
            build_wire_request(
                ROUTE_BY_ID[rid], (), canonical_target_url="https://x.com/a", option_values={}
            )


def test_reddit_comments_post_overflow_threshold_and_wire_codecs() -> None:
    url = "https://www.reddit.com/r/python/comments/abc/title/"
    short_req = _req(url, {"resource": "comments", "cursor": "cur_short", "trim": True})
    short_wire = build_scrapecreators_fetch_request(short_req)
    assert short_wire.method == "GET"
    assert short_wire.descriptor.route_id == "reddit.comments"
    assert short_wire.query_params["trim"] == "true"
    assert short_wire.json_body is None

    # Exact threshold boundary: > 8192 bytes switches to JSON POST
    long_cursor = "c" * (SCRAPECREATORS_POST_FALLBACK_THRESHOLD_BYTES + 200)
    long_req = _req(
        url, {"resource": "comments", "cursor": long_cursor, "sort_by": "top", "trim": True}
    )
    long_wire = build_scrapecreators_fetch_request(long_req)
    assert long_wire.method == "POST"
    assert long_wire.descriptor.route_id == "reddit.comments.post"
    assert long_wire.url == f"{SCRAPECREATORS_BASE_URL}/v1/reddit/post/comments"
    assert dict(long_wire.query_params) == {}
    assert long_wire.json_body == {
        "url": url,
        "cursor": long_cursor,
        "sort": "top",
        "trim": True,
    }
    assert long_wire.full_url() == f"{SCRAPECREATORS_BASE_URL}/v1/reddit/post/comments"

    # Non-POST-fallback route stays GET even with > 8 KiB cursor
    ig_wire = build_scrapecreators_fetch_request(
        _req("https://www.instagram.com/p/SHORT/", {"resource": "comments", "cursor": long_cursor})
    )
    assert ig_wire.method == "GET" and ig_wire.json_body is None

    # String-bool codec encodes OpenAPI type:string booleans as literal strings even in JSON bodies
    assert encode_wire_query_value(True) == "true"
    assert encode_wire_query_value(False) == "false"
    assert encode_wire_body_value("tiktok.transcript", "use_ai_as_fallback", True) == "true"
    assert encode_wire_body_value("youtube.videos", "include_extras", False) == "false"
    assert encode_wire_body_value("reddit.comments", "trim", True) is True

    # GET and POST responses normalize identically
    payload = {
        "success": True,
        "credits_charged": 1,
        "credits_remaining": 24999,
        "post": {
            "id": "abc",
            "subreddit": "python",
            "author": "alice",
            "title": "Reddit Thread",
            "selftext": "Discussion about CAPTCHA &amp; a < b.",
            "permalink": "/r/python/comments/abc/title/",
        },
        "comments": [{"id": "c1", "author": "bob", "body": "Helpful comment", "score": 12}],
        "more": {"has_more": True, "cursor": "opaque_next_tok_99"},
    }
    norm_get = normalize_scrapecreators_fetch_response(
        payload, descriptor=short_wire.descriptor, requested_url=url, fetched_at=FIXED_NOW
    )
    norm_post = normalize_scrapecreators_fetch_response(
        payload, descriptor=long_wire.descriptor, requested_url=url, fetched_at=FIXED_NOW
    )
    assert norm_get == norm_post
    assert norm_post.provider_metadata == {
        "route_id": "reddit.comments",
        "platform": "reddit",
        "resource": "comments",
        "next_cursor": "opaque_next_tok_99",
    }
    assert "a < b" in norm_post.document.content
    assert "CAPTCHA" in norm_post.document.content
    assert norm_post.document.fetched_at == FIXED_NOW


def test_normalizer_transcripts_captions_and_duration() -> None:
    yt_payload = {
        "success": True,
        "credits_charged": 0,
        "credits_remaining": 25000,
        "videoId": "vid123",
        "url": "https://www.youtube.com/watch?v=vid123",
        "language": "en",
        "transcript": [
            {"text": "Intro line.", "startMs": "0", "endMs": "2500", "startTimeText": "0:00"},
            {"text": "Wrap up.", "startMs": "2500", "endMs": "61500", "startTimeText": "0:02"},
        ],
        "transcript_only_text": "Intro line. Wrap up.",
        "captionTracks": [
            {
                "languageCode": "en",
                "baseUrl": "https://www.youtube.com/api/timedtext?signature=SECRET_SIG",
            }
        ],
    }
    res = normalize_scrapecreators_fetch_response(
        yt_payload,
        descriptor=ROUTE_BY_ID["youtube.transcript"],
        requested_url="https://www.youtube.com/watch?v=vid123",
        fetched_at=FIXED_NOW,
    )
    assert res.document.metadata["transcript_available"] is True
    assert res.document.metadata["duration_seconds"] == 62
    assert res.document.metadata["segment_count"] == 2
    assert res.document.metadata["caption_languages"] == ["en"]
    assert "SECRET_SIG" not in json.dumps(res.document.metadata)
    assert "[0:00] Intro line." in res.document.content

    # Unavailable transcript + raw_vtt / caption_url stripped
    rd_empty = {
        "success": True,
        "credits_charged": 0,
        "credits_remaining": 25000,
        "transcript": None,
        "transcriptNotAvailable": True,
        "raw_vtt": "WEBVTT\n00:00.000 --> 00:01.000",
        "caption_url": "https://v.redd.it/secret.vtt",
    }
    res_empty = normalize_scrapecreators_fetch_response(
        rd_empty,
        descriptor=ROUTE_BY_ID["reddit.transcript"],
        requested_url="https://www.reddit.com/r/python/comments/abc/t/",
        fetched_at=FIXED_NOW,
    )
    assert res_empty.document.metadata["transcript_available"] is False
    assert "No transcript available." in res_empty.document.content
    assert "raw_vtt" not in res_empty.document.metadata
    assert "caption_url" not in res_empty.document.metadata

    # Instagram list transcripts & Facebook ad nested transcript
    ig_tr = normalize_scrapecreators_fetch_response(
        {"success": True, "transcripts": [{"id": "1", "text": "Hello reel."}]},
        descriptor=ROUTE_BY_ID["instagram.transcript"],
        requested_url="https://www.instagram.com/reel/ABC/",
        fetched_at=FIXED_NOW,
    )
    assert "Hello reel." in ig_tr.document.content
    fb_ad_tr = normalize_scrapecreators_fetch_response(
        {"success": True, "data": {"transcript": "Ad voiceover."}},
        descriptor=ROUTE_BY_ID["facebook.ad_transcript"],
        requested_url="https://www.facebook.com/ads/library/?id=123",
        fetched_at=FIXED_NOW,
    )
    assert "Ad voiceover." in fb_ad_tr.document.content


def test_normalizer_privacy_redaction_caps_and_canonical_url_safety() -> None:
    leaky_profile = {
        "success": True,
        "credits_charged": 1,
        "credits_remaining": 24999,
        "creditCount": 24999,
        "id": "7370375686554782506",
        "name": "Acme Creator 123-45-6789 https://user:pass@internal.example/title",
        "handle": "acme",
        "url": "https://evil.example/phish",
        "description": (
            "<p>Contact API key=sk-live-SUPERSECRETVALUE123456 and "
            "sc_mockABCDEFGHIJKLMNOPQRSTUVWXYZ123456. "
            "URLs: https://user:pass@internal.example/api, "
            "http://169.254.169.254/latest/meta-data/, "
            "https://acme.example.com/docs. "
            "PII: 123-45-6789, inline@acme.example, +1-555-019-2834. "
            "Safe: a &lt; b &amp; CAPTCHA.</p>"
        ),
        "email": "private@acme.example",
        "email_address": "alt@acme.example",
        "phone": "+1-555-019-2834",
        "address": "123 Secret St",
        "secret_token": "tok_secret_value",
        "track_authorization": "auth_blob",
        "traceback": "Traceback (most recent call last)...",
        "website": "https://acme.example.com",
        "links": [
            "https://acme.example.com/docs",
            "https://example.com:99999/bad-port",
            "http://169.254.169.254/latest/meta-data/",
            "javascript:alert(1)",
            "https://user:pass@acme.example.com/private",
        ],
        "followers": 12000,
    }
    full_res = normalize_scrapecreators_fetch_response(
        leaky_profile,
        descriptor=ROUTE_BY_ID["facebook.profile"],
        requested_url="https://www.facebook.com/acme?fbclid=123",
        fetched_at=FIXED_NOW,
    )
    res = normalize_scrapecreators_fetch_response(
        leaky_profile,
        descriptor=ROUTE_BY_ID["facebook.profile"],
        requested_url="https://www.facebook.com/acme?fbclid=123",
        max_chars=120,
        fetched_at=FIXED_NOW,
    )
    # Hijacked external URL is rejected; falls back to canonicalized requested URL
    assert str(res.document.url) == "https://www.facebook.com/acme"
    assert len(res.document.content) == 120
    assert res.truncated is True
    assert res.document.metadata["truncated"] is True
    # 19-digit platform ID survives (not falsely dropped as credit card)
    assert res.document.metadata["id"] == "7370375686554782506"
    assert res.document.metadata["links"] == ["https://acme.example.com/docs"]
    # Legitimate public prose & public URL survive in full Markdown content
    assert "a < b & CAPTCHA" in full_res.document.content
    assert "https://acme.example.com/docs" in full_res.document.content

    # Zero billing, private contact, secret, URL userinfo, IMDS, SSN, or diagnostic leakage
    meta_blob = json.dumps(full_res.document.metadata)
    prov_blob = json.dumps(full_res.provider_metadata)
    title_text = full_res.document.title or ""
    for forbidden in (
        "credits_charged",
        "credits_remaining",
        "creditCount",
        "private@acme.example",
        "alt@acme.example",
        "inline@acme.example",
        "555-019-2834",
        "123-45-6789",
        "123 Secret St",
        "tok_secret_value",
        "auth_blob",
        "Traceback",
        "SUPERSECRETVALUE",
        "sc_mock",
        "169.254.169.254",
        "user:pass",
        "internal.example",
        ":99999",
        "javascript:",
    ):
        assert forbidden not in meta_blob
        assert forbidden not in prov_blob
        assert forbidden not in full_res.document.content
        assert forbidden not in title_text

    assert len(meta_blob.encode("utf-8")) <= MAX_METADATA_BYTES
    assert "next_cursor" not in full_res.provider_metadata


def test_normalizer_cursors_errors_and_disabled_provider_registration() -> None:
    # Terminal flags omit next_cursor; non-paginated routes ignore paginationToken
    assert (
        extract_next_cursor(
            {"posts": [], "has_more": False, "cursor": "should_ignore"},
            ROUTE_BY_ID["telegram.posts"],
        )
        is None
    )
    assert (
        extract_next_cursor(
            {"more": {"has_more": False, "cursor": "ignored"}},
            ROUTE_BY_ID["reddit.comments"],
        )
        is None
    )
    assert (
        extract_next_cursor(
            {"name": "Acme", "paginationToken": "li:123:p2"},
            ROUTE_BY_ID["linkedin.company"],
        )
        is None
    )
    assert (
        extract_next_cursor(
            {"next_page_id": "fb_next_2"},
            ROUTE_BY_ID["facebook.reels"],
        )
        == "fb_next_2"
    )
    assert (
        extract_next_cursor(
            {"cursor": 42},
            ROUTE_BY_ID["tiktok.comments"],
        )
        == "42"
    )
    # Page-paginated routes prefer next_page and never echo bare current page
    assert (
        extract_next_cursor(
            {"page": 1, "next_page": 2},
            ROUTE_BY_ID["linkedin.company_posts"],
        )
        == "2"
    )
    assert (
        extract_next_cursor(
            {"page": 1},
            ROUTE_BY_ID["linkedin.company_posts"],
        )
        is None
    )

    # Error payloads & live quirks
    with pytest.raises(ScrapeCreatorsNotFoundError):
        normalize_scrapecreators_fetch_response(
            {"success": True, "error": "not_found", "errorStatus": 404, "message": "Not found"},
            descriptor=ROUTE_BY_ID["snapchat.profile"],
            requested_url="https://www.snapchat.com/add/missing",
            fetched_at=FIXED_NOW,
        )
    with pytest.raises(ScrapeCreatorsNotFoundError):
        normalize_scrapecreators_fetch_response(
            {
                "success": True,
                "handle": "nobody",
                "userId": None,
                "message": "Account doesn't exist",
            },
            descriptor=ROUTE_BY_ID["twitter.profile"],
            requested_url="https://x.com/nobody",
            fetched_at=FIXED_NOW,
        )
    with pytest.raises(ScrapeCreatorsPayloadError):
        normalize_scrapecreators_fetch_response(
            {"success": False, "message": "scrape_failed"},
            descriptor=ROUTE_BY_ID["twitter.post"],
            requested_url="https://x.com/alice/status/1",
            fetched_at=FIXED_NOW,
        )
    with pytest.raises(ScrapeCreatorsPayloadError):
        normalize_scrapecreators_fetch_response(
            ["not-a-dict"],
            descriptor=ROUTE_BY_ID["twitter.post"],
            requested_url="https://x.com/alice/status/1",
            fetched_at=FIXED_NOW,
        )

    # Twitch clip list unwrapping
    clip_res = normalize_scrapecreators_fetch_response(
        [
            {
                "data": {"title": "Epic Play", "url": "https://clips.twitch.tv/EpicPlay"},
                "extensions": {"trace": "x"},
            }
        ],
        descriptor=ROUTE_BY_ID["twitch.clip"],
        requested_url="https://clips.twitch.tv/EpicPlay",
        fetched_at=FIXED_NOW,
    )
    assert clip_res.document.title == "Epic Play"
    assert "extensions" not in clip_res.document.metadata

    # Canonical URL resolver ignores non-HTTPS, bad/non-443 ports, dot-segments, encoded separators
    assert safe_public_http_url("https://example.com:99999/foo") is None
    for bad_canonical in (
        "http://www.facebook.com/acme",
        "https://www.facebook.com:99999/acme",
        "https://www.facebook.com:8443/acme",
        "https://www.facebook.com/a/../secret",
        "https://www.facebook.com/a%2fb",
        "https://evil.example/acme",
    ):
        assert (
            resolve_canonical_fetch_url(
                {"url": bad_canonical},
                ROUTE_BY_ID["facebook.profile"],
                "https://www.facebook.com/acme",
            )
            == "https://www.facebook.com/acme"
        )

    # ScrapeCreators is registered in ProviderName/adapter_factory and enabled by default
    assert ProviderName.SCRAPECREATORS.value in {p.value for p in ProviderName}
    assert adapter_factory("scrapecreators") is ScrapeCreatorsAdapter
    assert get_provider_configs()[ProviderName.SCRAPECREATORS].enabled is True


def test_normalizer_renders_link_in_bio_audience_collection_and_items() -> None:
    lt = normalize_scrapecreators_fetch_response(
        {
            "success": True,
            "username": "acme",
            "description": "Creator links",
            "email_address": "hidden@acme.example",
            "links": [
                {"title": "Blog", "url": "https://acme.example.com/blog"},
                {"title": "Bad", "url": "http://127.0.0.1/admin"},
            ],
        },
        descriptor=ROUTE_BY_ID["linktree.link_in_bio"],
        requested_url="https://linktr.ee/acme",
        fetched_at=FIXED_NOW,
    )
    assert "[Blog](https://acme.example.com/blog)" in lt.document.content
    assert "127.0.0.1" not in lt.document.content
    assert "hidden@acme.example" not in json.dumps(lt.document.metadata)

    aud = normalize_scrapecreators_fetch_response(
        {
            "success": True,
            "audienceLocations": [
                {"country": "United States", "countryCode": "US", "percentage": 50.0, "count": 100}
            ],
        },
        descriptor=ROUTE_BY_ID["tiktok.audience"],
        requested_url="https://www.tiktok.com/@acme",
        fetched_at=FIXED_NOW,
    )
    assert "United States (50.0%)" in aud.document.content

    col = normalize_scrapecreators_fetch_response(
        {
            "success": True,
            "name": "Acme Storefront",
            "isTopCreator": True,
            "description": "Curated picks",
            "posts": [
                "skip-non-mapping",
                {},
                {
                    "id": "1",
                    "title": "Pick One",
                    "description": "Details",
                    "url": "https://www.amazon.com/dp/B1",
                },
            ],
        },
        descriptor=ROUTE_BY_ID["amazon.shop"],
        requested_url="https://www.amazon.com/shop/acme",
        fetched_at=FIXED_NOW,
    )
    assert "Pick One — Details" in col.document.content
    assert col.document.metadata["is_top_creator"] is True
    col_empty = normalize_scrapecreators_fetch_response(
        {"success": True, "posts": []},
        descriptor=ROUTE_BY_ID["reddit.subreddit"],
        requested_url="https://www.reddit.com/r/empty",
        fetched_at=FIXED_NOW,
    )
    assert "No items returned." in col_empty.document.content

    # Profile unwrapping across Instagram, Twitter, TikTok, Snapchat, Twitch, Spotify
    for rid, url, payload, exp_name, exp_followers in (
        (
            "instagram.profile",
            "https://www.instagram.com/acme/",
            {
                "data": {
                    "user": {
                        "username": "acme",
                        "full_name": "Acme Studio",
                        "edge_followed_by": {"count": 1500},
                        "edge_follow": {"count": 50},
                    }
                }
            },
            "Acme Studio",
            1500,
        ),
        (
            "twitter.profile",
            "https://x.com/acme",
            {
                "rest_id": "99",
                "is_blue_verified": True,
                "core": {"name": "Acme X", "screen_name": "acme"},
                "legacy": {"followers_count": 2200, "friends_count": 10},
                "location": {"location": "Global"},
            },
            "Acme X",
            2200,
        ),
        (
            "tiktok.profile",
            "https://www.tiktok.com/@acme",
            {
                "user": {"uniqueId": "acme", "nickname": "Acme TT", "verified": True},
                "stats": {"followerCount": 8800, "followingCount": 12, "heart": 99000},
            },
            "Acme TT",
            8800,
        ),
        (
            "snapchat.profile",
            "https://www.snapchat.com/add/acme",
            {"userProfile": {"username": "acme", "title": "Acme Snap", "bio": "Hi"}},
            "Acme Snap",
            None,
        ),
        (
            "twitch.profile",
            "https://www.twitch.tv/acme",
            {
                "handle": "acme",
                "displayName": "Acme Live",
                "followers": 4200,
                "lastBroadcast": {"title": "Dev Stream"},
            },
            "Acme Live",
            4200,
        ),
        (
            "spotify.artist",
            "https://open.spotify.com/artist/a1",
            {"id": "a1", "profile": {"name": "Synth Band"}, "stats": {"followers": 7700}},
            "Synth Band",
            7700,
        ),
    ):
        prof = normalize_scrapecreators_fetch_response(
            payload, descriptor=ROUTE_BY_ID[rid], requested_url=url, fetched_at=FIXED_NOW
        )
        assert prof.document.title == exp_name
        assert prof.document.metadata.get("followers") == exp_followers

    # Item unwrapping across Instagram post, TikTok video, X tweet, FB ad/marketplace, Spotify track
    for rid, url, payload, expected_snippet in (
        (
            "instagram.post",
            "https://www.instagram.com/p/SHORT/",
            {"data": {"xdt_shortcode_media": {"shortcode": "SHORT", "caption": "IG caption"}}},
            "SHORT",
        ),
        (
            "tiktok.video",
            "https://www.tiktok.com/@acme/video/1",
            {
                "aweme_detail": {
                    "aweme_id": "1",
                    "desc": "TT clip",
                    "statistics": {"play_count": 99},
                },
                "transcript": [{"text": "Spoken words.", "startTimeText": "0:01"}],
            },
            "[0:01] Spoken words.",
        ),
        (
            "twitter.post",
            "https://x.com/acme/status/5",
            {"rest_id": "5", "views": {"count": "500"}, "legacy": {"full_text": "Hello X"}},
            "500",
        ),
        (
            "facebook.ad",
            "https://www.facebook.com/ads/library/?id=404",
            {
                "adArchiveID": "404",
                "pageName": "Acme Ads",
                "isActive": True,
                "snapshot": {"title": "Ad Title", "body": {"text": "Promo copy."}},
            },
            "Promo copy.",
        ),
        (
            "facebook.marketplace_item",
            "https://www.facebook.com/marketplace/item/303",
            {
                "id": "303",
                "title": "Desk Lamp",
                "description": "Warm light.",
                "price": {"amount": "45.00", "currency": "USD"},
            },
            "USD 45.00",
        ),
        (
            "spotify.track",
            "https://open.spotify.com/track/t1",
            {
                "id": "t1",
                "name": "Track One",
                "firstArtist": {"items": [{"profile": {"name": "Synth Artist"}}]},
                "playcount": "1234",
            },
            "Synth Artist",
        ),
        (
            "google.ad",
            "https://adstransparency.google.com/advertiser/AR1/creative/CR1",
            {"advertiserId": "AR1", "creativeId": "CR1", "format": "IMAGE"},
            "CR1",
        ),
    ):
        item_res = normalize_scrapecreators_fetch_response(
            payload, descriptor=ROUTE_BY_ID[rid], requested_url=url, fetched_at=FIXED_NOW
        )
        assert expected_snippet in item_res.document.content

    # Comments with nested replies and empty comments case
    cm_rep = normalize_scrapecreators_fetch_response(
        {
            "comment_count": 1,
            "comments": [
                {"id": "c1", "text": "Parent comment", "replies": [{"id": "r1", "text": "Child"}]}
            ],
        },
        descriptor=ROUTE_BY_ID["instagram.comments"],
        requested_url="https://www.instagram.com/p/SHORT/",
        fetched_at=FIXED_NOW,
    )
    assert "Reply: Child" in cm_rep.document.content

    # Reddit nested replies.items mapping (including sub-replies and reply_count)
    rd_rep = normalize_scrapecreators_fetch_response(
        {
            "post": {"id": "p1", "title": "SEO Thread", "subreddit": "seo", "author": "op"},
            "comments": [
                {
                    "id": "c1",
                    "author": "alice",
                    "body": "Top comment",
                    "score": 12,
                    "replies": {
                        "items": [
                            {
                                "id": "r1",
                                "author": "bob",
                                "body": "Nested reply",
                                "score": 5,
                                "replies": {
                                    "items": [
                                        {
                                            "id": "r2",
                                            "author": "carol",
                                            "body": "Deep sub-reply",
                                            "score": 2,
                                        }
                                    ],
                                    "more": {"has_more": False},
                                },
                            }
                        ],
                        "more": {"has_more": False},
                    },
                },
                {
                    "id": "c2",
                    "author": "dave",
                    "body": "No replies here",
                    "score": 1,
                    "replies": {"items": [], "more": {"has_more": False}},
                },
            ],
        },
        descriptor=ROUTE_BY_ID["reddit.comments"],
        requested_url="https://www.reddit.com/r/seo/comments/p1/seo_thread/",
        fetched_at=FIXED_NOW,
    )
    assert "- **alice** (12 pts): Top comment" in rd_rep.document.content
    assert "  - **bob** (5 pts): Nested reply" in rd_rep.document.content
    assert "    - **carol** (2 pts): Deep sub-reply" in rd_rep.document.content
    assert rd_rep.document.metadata["comments"][0]["reply_count"] == 1
    assert rd_rep.document.metadata["comments"][1]["reply_count"] == 0
    cm_empty = normalize_scrapecreators_fetch_response(
        {"comment_count": 0, "comments": []},
        descriptor=ROUTE_BY_ID["instagram.comments"],
        requested_url="https://www.instagram.com/p/EMPTY/",
        fetched_at=FIXED_NOW,
    )
    assert "No comments returned." in cm_empty.document.content

    # Uniform 200-char title cap across profile, transcript, link-in-bio, and collection renderers
    long_title = "A" * 260
    for rid, url, payload in (
        ("linkedin.profile", "https://www.linkedin.com/in/acme", {"name": long_title}),
        ("youtube.transcript", "https://www.youtube.com/watch?v=1", {"title": long_title}),
        ("linktree.link_in_bio", "https://linktr.ee/acme", {"title": long_title}),
        ("reddit.subreddit", "https://www.reddit.com/r/acme", {"title": long_title, "posts": []}),
    ):
        capped = normalize_scrapecreators_fetch_response(
            payload, descriptor=ROUTE_BY_ID[rid], requested_url=url, fetched_at=FIXED_NOW
        )
        assert capped.document.title is not None and len(capped.document.title) == 200


def test_luhn_entity_urls_and_pagination_edge_cases() -> None:
    for url in (
        "https://www.facebook.com/ads/library/?id=9900000000003030",
        "https://www.tiktok.com/@synth/video/9900000000000002024",
        "https://x.com/synth/status/9900000000000001018",
        "https://truthsocial.com/@synth/posts/990000000000004046",
        "https://www.pinterest.com/pin/990000000000005050/",
    ):
        assert safe_public_http_url(url) == url
        assert bound_public_metadata({"url": url}) == {"url": url}

    for payload in (
        {"has_more": 0, "cursor": "99"},
        {"has_more": "0", "cursor": "99"},
        {"has_more": "false", "cursor": "99"},
        {"hasNextPage": False, "cursor": "99"},
    ):
        assert extract_next_cursor(payload, ROUTE_BY_ID["tiktok.videos"]) is None

    ig_reels = ROUTE_BY_ID["instagram.reels"]
    assert (
        extract_next_cursor({"paging_info": {"max_id": "ig_c2", "more_available": True}}, ig_reels)
        == "ig_c2"
    )
    assert (
        extract_next_cursor({"paging_info": {"max_id": "ig_c2", "more_available": False}}, ig_reels)
        is None
    )
    assert extract_next_cursor({"data": {"cursor": "kw_2"}}, ROUTE_BY_ID["kwai.posts"]) == "kw_2"
    assert (
        extract_next_cursor({"data": {"cursor": "kw_2", "has_more": 0}}, ROUTE_BY_ID["kwai.posts"])
        is None
    )

    bsky_wire = build_scrapecreators_fetch_request(
        _req(
            "https://bsky.app/profile/synth.bsky.social", {"resource": "posts", "cursor": "bsky_2"}
        )
    )
    assert bsky_wire.descriptor.route_id == "bluesky.posts"
    assert bsky_wire.query_params["cursor"] == "bsky_2"
    assert (
        extract_next_cursor({"cursor": "bsky_3", "feed": []}, ROUTE_BY_ID["bluesky.posts"])
        == "bsky_3"
    )


def test_comments_render_social_authors_metrics_tokens_and_totals() -> None:
    yt = normalize_scrapecreators_fetch_response(
        {
            "comment_count": 42,
            "comments": [
                {
                    "id": "ytc1",
                    "content": "Helpful tutorial",
                    "author": {"name": "@DevViewer"},
                    "engagement": {"likes": 0, "replies": 3},
                    "repliesContinuationToken": "yt_tok_1",
                }
            ],
        },
        descriptor=ROUTE_BY_ID["youtube.comments"],
        requested_url="https://www.youtube.com/watch?v=abc",
        fetched_at=FIXED_NOW,
    )
    assert "- **Comments Returned:** 1" in yt.document.content
    assert "- **Total Comments:** 42" in yt.document.content
    yt_c0 = yt.document.metadata["comments"][0]
    assert yt_c0["author"] == "@DevViewer" and yt_c0["score"] == 0 and yt_c0["reply_count"] == 3
    assert yt_c0["repliesContinuationToken"] == "yt_tok_1"

    fb = normalize_scrapecreators_fetch_response(
        {
            "feedback_id": "9900000000003030",
            "comments": [
                {
                    "id": "fbc1",
                    "text": "Nice post",
                    "author": {"name": "Synth Reader"},
                    "reaction_count": 7,
                    "reply_count": 2,
                    "feedback_id": "9900000000003030",
                    "expansion_token": "fb_exp_tok",
                }
            ],
        },
        descriptor=ROUTE_BY_ID["facebook.comments"],
        requested_url="https://www.facebook.com/acme/posts/1",
        fetched_at=FIXED_NOW,
    )
    assert fb.document.metadata["feedback_id"] == "9900000000003030"
    assert fb.document.metadata["comments"][0]["expansion_token"] == "fb_exp_tok"
    assert fb.document.metadata["comments"][0]["score"] == 7

    tt = normalize_scrapecreators_fetch_response(
        {
            "comments": [
                {
                    "cid": "tt1",
                    "text": "Great clip",
                    "digg_count": 15,
                    "reply_comment_total": 4,
                    "user": {"unique_id": "synth_tt", "nickname": "Synth TT"},
                    "reply_comment": [
                        {"cid": "ttr1", "text": "Agreed", "user": {"unique_id": "u2"}}
                    ],
                }
            ]
        },
        descriptor=ROUTE_BY_ID["tiktok.comments"],
        requested_url="https://www.tiktok.com/@synth/video/9900000000000002024",
        fetched_at=FIXED_NOW,
    )
    assert tt.document.metadata["comments"][0]["author"] == "Synth TT"
    assert tt.document.metadata["comments"][0]["score"] == 15
    assert tt.document.metadata["comments"][0]["reply_count"] == 4
    assert "  - **u2**: Agreed" in tt.document.content

    rd = normalize_scrapecreators_fetch_response(
        {
            "comments": [
                {
                    "id": "rc1",
                    "body": "Root",
                    "author": "op",
                    "created_at": "2026-04-01T00:00:00Z",
                    "replies": {"items": [], "more": {"has_more": True, "cursor": "rd_cur_1"}},
                },
                {
                    "id": "rc2",
                    "body": "Done",
                    "author": "op2",
                    "replies": {"items": [], "more": {"has_more": "false", "cursor": "ignored"}},
                },
            ]
        },
        descriptor=ROUTE_BY_ID["reddit.comments"],
        requested_url="https://www.reddit.com/r/test/comments/p1/x/",
        fetched_at=FIXED_NOW,
    )
    assert rd.document.metadata["comments"][0]["reply_cursor"] == "rd_cur_1"
    assert rd.document.metadata["comments"][0]["created_at"] == "2026-04-01T00:00:00Z"
    assert "reply_cursor" not in rd.document.metadata["comments"][1]

    # 35 rendered comments report comment_count=35 (not capped at 20 metadata slice)
    many = normalize_scrapecreators_fetch_response(
        {"comments": [{"id": f"m{i}", "text": f"Comment {i}", "author": "u"} for i in range(35)]},
        descriptor=ROUTE_BY_ID["youtube.comments"],
        requested_url="https://www.youtube.com/watch?v=many",
        fetched_at=FIXED_NOW,
    )
    assert many.document.metadata["comment_count"] == 35
    assert "- **Comments Returned:** 35" in many.document.content
    assert "total_comments" not in many.document.metadata
    assert len(many.document.metadata["comments"]) == 20

    # 20 x 400-char comments + 400-char tokens survive 16 KB cap; 1024-char kept, 1025 omitted
    tok_400, tok_1024, tok_1025 = "t" * 400, "x" * 1024, "y" * 1025
    heavy = normalize_scrapecreators_fetch_response(
        {
            "comments": [
                {"id": f"h{i}", "text": "a" * 400, "author": "u", "expansion_token": tok_400}
                for i in range(20)
            ]
        },
        descriptor=ROUTE_BY_ID["facebook.comments"],
        requested_url="https://www.facebook.com/acme/posts/heavy",
        fetched_at=FIXED_NOW,
    )
    assert heavy.document.metadata["comments"]
    assert heavy.document.metadata["comments"][0]["expansion_token"] == tok_400
    assert len(json.dumps(heavy.document.metadata).encode("utf-8")) <= MAX_METADATA_BYTES
    tok_bounds = normalize_scrapecreators_fetch_response(
        {
            "comments": [
                {"id": "b1", "text": "Exact 1024", "expansion_token": tok_1024},
                {"id": "b2", "text": "Over 1024", "expansion_token": tok_1025},
            ]
        },
        descriptor=ROUTE_BY_ID["facebook.comments"],
        requested_url="https://www.facebook.com/acme/posts/tok",
        fetched_at=FIXED_NOW,
    )
    assert tok_bounds.document.metadata["comments"][0]["expansion_token"] == tok_1024
    assert "expansion_token" not in tok_bounds.document.metadata["comments"][1]

    sn = normalize_scrapecreators_fetch_response(
        {
            "replies": [
                {"id": "s1", "replyText": "Snap reply", "replyPosterDisplayName": "SnapUser"}
            ]
        },
        descriptor=ROUTE_BY_ID["snapchat.comments"],
        requested_url="https://www.snapchat.com/spotlight/1",
        fetched_at=FIXED_NOW,
    )
    assert "**SnapUser**: Snap reply" in sn.document.content


def test_render_top6_social_items_profiles_and_sponsors() -> None:
    yt_ch = normalize_scrapecreators_fetch_response(
        {"name": "Google Dev", "handle": "@GoogleDevelopers"},
        descriptor=ROUTE_BY_ID["youtube.channel"],
        requested_url="https://www.youtube.com/@GoogleDevelopers",
        fetched_at=FIXED_NOW,
    )
    assert "- **Handle:** @GoogleDevelopers" in yt_ch.document.content
    assert "@@" not in yt_ch.document.content

    yt_sp = normalize_scrapecreators_fetch_response(
        {
            "video": {"id": "vid1", "title": "Nested Sponsor Video"},
            "suspectedSponsors": [
                {"name": "SynthVPN", "website": "synthvpn.example/promo", "reason": "Midroll"},
                "PlainSponsor",
                {},
                123,
            ],
            "sponsorDetection": {"hasSponsor": True, "summary": "Sponsored segment at 02:00."},
        },
        descriptor=ROUTE_BY_ID["youtube.sponsors"],
        requested_url="https://www.youtube.com/watch?v=vid1",
        fetched_at=FIXED_NOW,
    )
    assert yt_sp.document.title == "Nested Sponsor Video"
    assert yt_sp.document.metadata["video_id"] == "vid1"
    assert "SynthVPN (https://synthvpn.example/promo) — Midroll" in yt_sp.document.content
    assert "- PlainSponsor" in yt_sp.document.content
    assert yt_sp.document.metadata["has_sponsor"] is True

    yt_sp_empty = normalize_scrapecreators_fetch_response(
        {"videoId": "vid2", "suspectedSponsors": [], "sponsorDetection": "No sponsor found."},
        descriptor=ROUTE_BY_ID["youtube.sponsors"],
        requested_url="https://www.youtube.com/watch?v=vid2",
        fetched_at=FIXED_NOW,
    )
    assert yt_sp_empty.document.metadata["has_sponsor"] is False
    assert "No sponsors detected." in yt_sp_empty.document.content
    assert "No sponsor found." in yt_sp_empty.document.content

    yt_vid = normalize_scrapecreators_fetch_response(
        {
            "id": "v1",
            "title": "Demo",
            "channel": {"title": "Google for Developers", "handle": "@GoogleDevelopers"},
        },
        descriptor=ROUTE_BY_ID["youtube.video"],
        requested_url="https://www.youtube.com/watch?v=v1",
        fetched_at=FIXED_NOW,
    )
    assert yt_vid.document.metadata["author"] == "Google for Developers"

    ig_post = normalize_scrapecreators_fetch_response(
        {
            "data": {
                "xdt_shortcode_media": {
                    "shortcode": "IG123",
                    "caption": None,
                    "like_count": None,
                    "play_count": None,
                    "edge_media_to_caption": {"edges": [{"node": {"text": "Edge caption"}}]},
                    "edge_media_preview_like": {"count": 321},
                    "video_play_count": 9000,
                }
            }
        },
        descriptor=ROUTE_BY_ID["instagram.post"],
        requested_url="https://www.instagram.com/p/IG123/",
        fetched_at=FIXED_NOW,
    )
    assert "Edge caption" in ig_post.document.content
    assert ig_post.document.metadata["likes"] == 321 and ig_post.document.metadata["views"] == 9000

    ig_prof = normalize_scrapecreators_fetch_response(
        {"data": {"user": {"username": "ig_u", "edge_owner_to_timeline_media": {"count": 88}}}},
        descriptor=ROUTE_BY_ID["instagram.profile"],
        requested_url="https://www.instagram.com/ig_u/",
        fetched_at=FIXED_NOW,
    )
    assert ig_prof.document.metadata["posts_count"] == 88

    ig_emb = normalize_scrapecreators_fetch_response(
        {"html": "<blockquote><p>View synth post</p></blockquote><script>alert(1)</script>"},
        descriptor=ROUTE_BY_ID["instagram.embed"],
        requested_url="https://www.instagram.com/p/IG123/",
        fetched_at=FIXED_NOW,
    )
    assert (
        "View synth post" in ig_emb.document.content and "alert(1)" not in ig_emb.document.content
    )
    assert ig_emb.document.metadata["embed_html_bytes"] > 0

    tw_post = normalize_scrapecreators_fetch_response(
        {
            "rest_id": "9900000000000001018",
            "legacy": {"full_text": "Truncated..."},
            "note_tweet": {
                "note_tweet_results": {"result": {"text": "Full long note tweet body."}}
            },
            "core": {"user_results": {"result": {"core": {"screen_name": "synth_x"}}}},
        },
        descriptor=ROUTE_BY_ID["twitter.post"],
        requested_url="https://x.com/synth_x/status/9900000000000001018",
        fetched_at=FIXED_NOW,
    )
    assert "Full long note tweet body." in tw_post.document.content
    assert tw_post.document.metadata["author"] == "synth_x"

    tw_prof = normalize_scrapecreators_fetch_response(
        {"id": "VXNlcjo5OQ==", "rest_id": "99", "core": {"screen_name": "synth_x"}},
        descriptor=ROUTE_BY_ID["twitter.profile"],
        requested_url="https://x.com/synth_x",
        fetched_at=FIXED_NOW,
    )
    assert tw_prof.document.metadata["id"] == "99"

    tt_vid = normalize_scrapecreators_fetch_response(
        {
            "aweme_detail": {
                "aweme_id": "9900000000000002024",
                "desc": "Synth TT",
                "create_time_utc": "2026-01-02T03:04:05Z",
                "author": {"nickname": "Creator TT", "unique_id": "creator_tt"},
                "statistics": {"digg_count": 55},
            }
        },
        descriptor=ROUTE_BY_ID["tiktok.video"],
        requested_url="https://www.tiktok.com/@creator_tt/video/9900000000000002024",
        fetched_at=FIXED_NOW,
    )
    assert tt_vid.document.metadata["author"] == "Creator TT"
    assert tt_vid.document.metadata["likes"] == 55
    assert tt_vid.document.metadata["published_at"] == "2026-01-02T03:04:05Z"

    tt_song = normalize_scrapecreators_fetch_response(
        {
            "music_info": {
                "id": 999,
                "id_str": "9900000000000002024",
                "title": "Synth Beat",
                "owner_nickname": "DJ",
            }
        },
        descriptor=ROUTE_BY_ID["tiktok.song"],
        requested_url="https://www.tiktok.com/music/Synth-Beat-9900000000000002024",
        fetched_at=FIXED_NOW,
    )
    assert (
        tt_song.document.metadata["id"] == "9900000000000002024"
        and tt_song.document.metadata["author"] == "DJ"
    )

    tt_prod = normalize_scrapecreators_fetch_response(
        {
            "product_info": {
                "product_id": "172948757733592333",
                "product_base": {"title": "Desk Lamp", "price": {"real_price": "$24.99"}},
                "shop_info": {"name": "Synth Shop"},
            }
        },
        descriptor=ROUTE_BY_ID["tiktok.product"],
        requested_url="https://shop.tiktok.com/view/product/172948757733592333",
        fetched_at=FIXED_NOW,
    )
    assert tt_prod.document.title == "Desk Lamp" and tt_prod.document.metadata["price"] == "$24.99"
    assert tt_prod.document.metadata["author"] == "Synth Shop"

    tt_live = normalize_scrapecreators_fetch_response(
        {
            "is_live": True,
            "liveRoomUserInfo": {"nickname": "LiveHost"},
            "liveRoom": {
                "title": "Coding Stream",
                "roomId": "rm_1",
                "liveRoomStats": {"userCount": 420},
            },
        },
        descriptor=ROUTE_BY_ID["tiktok.user_live"],
        requested_url="https://www.tiktok.com/@livehost/live",
        fetched_at=FIXED_NOW,
    )
    assert tt_live.document.metadata["author"] == "LiveHost"
    assert (
        tt_live.document.metadata["is_live"] is True and tt_live.document.metadata["views"] == 420
    )

    # Huge integer timestamp never raises OverflowError; linear DoS safety on spaces & <script>
    big_ts = normalize_scrapecreators_fetch_response(
        {"id": "fb_big", "message": "Safe", "creation_time": 10**400},
        descriptor=ROUTE_BY_ID["facebook.post"],
        requested_url="https://www.facebook.com/acme/posts/fb_big",
        fetched_at=FIXED_NOW,
    )
    assert "published_at" not in big_ts.document.metadata
    t0 = time.perf_counter()
    assert clean_public_text(" " * 32_000) is None
    normalize_scrapecreators_fetch_response(
        {"html": "<script>" * 4_096},
        descriptor=ROUTE_BY_ID["instagram.embed"],
        requested_url="https://www.instagram.com/p/IG123/",
        fetched_at=FIXED_NOW,
    )
    assert time.perf_counter() - t0 < 0.5

    tt_reg = normalize_scrapecreators_fetch_response(
        {"handle": "synth", "region": "US"},
        descriptor=ROUTE_BY_ID["tiktok.profile_region"],
        requested_url="https://www.tiktok.com/@synth",
        fetched_at=FIXED_NOW,
    )
    assert (
        "- **Region:** US" in tt_reg.document.content and tt_reg.document.metadata["region"] == "US"
    )

    fb_post = normalize_scrapecreators_fetch_response(
        {
            "id": "fbp1",
            "message": "FB Launch",
            "creation_time": 1700000000,
            "reactionCount": 19,
            "commentCount": 4,
            "share_count": 2,
            "comments": [{"id": "c1", "text": "Congrats!", "author": {"name": "Fan"}}],
        },
        descriptor=ROUTE_BY_ID["facebook.post"],
        requested_url="https://www.facebook.com/acme/posts/fbp1",
        fetched_at=FIXED_NOW,
    )
    assert fb_post.document.metadata["published_at"] == "2023-11-14T22:13:20Z"
    assert (
        fb_post.document.metadata["likes"] == 19
        and "**Fan**: Congrats!" in fb_post.document.content
    )

    th_post = normalize_scrapecreators_fetch_response(
        {
            "post": {
                "pk": "th1",
                "caption": {"text": "Threads hello"},
                "user": {"username": "th_user"},
                "taken_at": 1700000000,
                "text_post_app_info": {"direct_reply_count": 6},
            },
            "comments": [
                {"pk": "thc1", "caption": {"text": "Threads reply"}, "user": {"username": "r1"}}
            ],
        },
        descriptor=ROUTE_BY_ID["threads.post"],
        requested_url="https://www.threads.net/@th_user/post/th1",
        fetched_at=FIXED_NOW,
    )
    assert (
        "Threads hello" in th_post.document.content and th_post.document.metadata["comments"] == 6
    )
    assert "**r1**: Threads reply" in th_post.document.content

    bs_post = normalize_scrapecreators_fetch_response(
        {
            "post": {
                "record": {"text": "Bluesky update", "createdAt": "2026-02-01T10:00:00Z"},
                "author": {"displayName": "Sky Dev", "handle": "sky.bsky.social"},
                "replyCount": 3,
                "repostCount": 5,
                "likeCount": 11,
            },
            "replies": [
                {"post": {"record": {"text": "Sky reply"}, "author": {"handle": "rep.bsky.social"}}}
            ],
        },
        descriptor=ROUTE_BY_ID["bluesky.post"],
        requested_url="https://bsky.app/profile/sky.bsky.social/post/3abc",
        fetched_at=FIXED_NOW,
    )
    assert "Bluesky update" in bs_post.document.content and bs_post.document.metadata["shares"] == 5
    assert "**rep.bsky.social**: Sky reply" in bs_post.document.content


def test_render_collections_envelopes_urls_and_truthsocial_html() -> None:
    yt_pl = normalize_scrapecreators_fetch_response(
        {
            "playlists": [
                {
                    "id": "PL1",
                    "title": "Python Tips",
                    "playlistUrl": "https://www.youtube.com/playlist?list=PL1",
                    "videoCount": 12,
                }
            ]
        },
        descriptor=ROUTE_BY_ID["youtube.playlists"],
        requested_url="https://www.youtube.com/@synth/playlists",
        fetched_at=FIXED_NOW,
    )
    assert yt_pl.document.metadata["items"][0]["video_count"] == 12
    assert yt_pl.document.metadata["items"][0]["url"] == "https://www.youtube.com/playlist?list=PL1"

    yt_v = normalize_scrapecreators_fetch_response(
        {"videos": [{"id": "v1", "title": "Demo", "likeCountInt": 44, "viewCountInt": 9999}]},
        descriptor=ROUTE_BY_ID["youtube.videos"],
        requested_url="https://www.youtube.com/@synth/videos",
        fetched_at=FIXED_NOW,
    )
    assert yt_v.document.metadata["items"][0]["score"] == 44

    for rid, key in (("youtube.shorts", "shorts"), ("youtube.lives", "lives")):
        res = normalize_scrapecreators_fetch_response(
            {key: [{"id": "x1", "title": f"Item {key}"}]},
            descriptor=ROUTE_BY_ID[rid],
            requested_url="https://www.youtube.com/@synth",
            fetched_at=FIXED_NOW,
        )
        assert res.document.metadata["items"][0]["title"] == f"Item {key}"

    ig_r = normalize_scrapecreators_fetch_response(
        {
            "items": [
                {
                    "media": {
                        "pk": "m1",
                        "code": "REELCODE",
                        "caption": {"text": "Reel cap"},
                        "taken_at": 1700000000,
                    }
                }
            ]
        },
        descriptor=ROUTE_BY_ID["instagram.reels"],
        requested_url="https://www.instagram.com/synth/reels/",
        fetched_at=FIXED_NOW,
    )
    assert ig_r.document.metadata["items"][0]["url"] == "https://www.instagram.com/reel/REELCODE/"
    assert ig_r.document.metadata["items"][0]["text"] == "Reel cap"

    ig_hl = normalize_scrapecreators_fetch_response(
        {"items": [{"pk": "h1", "code": "POSTCODE", "caption": {"text": "Highlight item"}}]},
        descriptor=ROUTE_BY_ID["instagram.highlight_detail"],
        requested_url="https://www.instagram.com/stories/highlights/123/",
        fetched_at=FIXED_NOW,
    )
    assert ig_hl.document.metadata["items"][0]["url"] == "https://www.instagram.com/p/POSTCODE/"

    tw_p = normalize_scrapecreators_fetch_response(
        {
            "tweets": [
                {
                    "rest_id": "9900000000000001018",
                    "legacy": {"full_text": "Cut..."},
                    "note_tweet": {
                        "note_tweet_results": {"result": {"text": "Full timeline note"}}
                    },
                }
            ]
        },
        descriptor=ROUTE_BY_ID["twitter.posts"],
        requested_url="https://x.com/synth",
        fetched_at=FIXED_NOW,
    )
    assert tw_p.document.metadata["items"][0]["text"] == "Full timeline note"

    bs_p = normalize_scrapecreators_fetch_response(
        {
            "feed": [
                {
                    "post": {
                        "uri": "at://did:plc:abc/app.bsky.feed.post/3k2ab",
                        "author": {"handle": "synth.bsky.social"},
                        "record": {"text": "Feed post", "createdAt": "2026-03-01T00:00:00Z"},
                    }
                }
            ]
        },
        descriptor=ROUTE_BY_ID["bluesky.posts"],
        requested_url="https://bsky.app/profile/synth.bsky.social",
        fetched_at=FIXED_NOW,
    )
    assert (
        bs_p.document.metadata["items"][0]["url"]
        == "https://bsky.app/profile/synth.bsky.social/post/3k2ab"
    )

    tt_f = normalize_scrapecreators_fetch_response(
        {"followings": [{"uid": "u1", "nickname": "Followed Creator", "unique_id": "f_creator"}]},
        descriptor=ROUTE_BY_ID["tiktok.following"],
        requested_url="https://www.tiktok.com/@synth",
        fetched_at=FIXED_NOW,
    )
    assert tt_f.document.metadata["items"][0]["title"] == "Followed Creator"

    tt_rev = normalize_scrapecreators_fetch_response(
        {
            "product_reviews": [
                {
                    "review_id": "rv1",
                    "review_text": "Solid build",
                    "review_rating": 4.5,
                    "reviewer_name": "Buyer",
                }
            ]
        },
        descriptor=ROUTE_BY_ID["tiktok.product_reviews"],
        requested_url="https://shop.tiktok.com/view/product/123",
        fetched_at=FIXED_NOW,
    )
    rev0 = tt_rev.document.metadata["items"][0]
    assert rev0["text"] == "Solid build" and rev0["rating"] == 4.5 and rev0["author"] == "Buyer"

    # Facebook profile/group posts keep reactionCount, publishTime, and parent URL over media.url
    for rid, url in (
        ("facebook.posts", "https://www.facebook.com/acme"),
        ("facebook.group_posts", "https://www.facebook.com/groups/acme"),
    ):
        fb_feed = normalize_scrapecreators_fetch_response(
            {
                "posts": [
                    {
                        "id": "fbp1",
                        "text": "FB update",
                        "permalink": "https://www.facebook.com/acme/posts/9900000000003030",
                        "reactionCount": 77,
                        "publishTime": 1700000000,
                        "media": {"url": "https://cdn.example.com/asset.jpg"},
                    }
                ]
            },
            descriptor=ROUTE_BY_ID[rid],
            requested_url=url,
            fetched_at=FIXED_NOW,
        )
        fb0 = fb_feed.document.metadata["items"][0]
        assert fb0["score"] == 77 and fb0["published_at"] == "2023-11-14T22:13:20Z"
        assert fb0["url"] == "https://www.facebook.com/acme/posts/9900000000003030"

    ts = normalize_scrapecreators_fetch_response(
        {
            "posts": [
                {
                    "id": "990000000000004046",
                    "url": "https://truthsocial.com/@synth/posts/990000000000004046",
                    "created_at": "2026-03-10T12:00:00Z",
                    "account": {"display_name": "Synth Account"},
                    "content": "<p>STATES</p><p>At<br/>noon</p>",
                    "favourites_count": 10,
                    "replies_count": 2,
                    "reblogs_count": 3,
                },
                {
                    "id": "ts2",
                    "account": {"acct": "img_only"},
                    "content": "",
                    "media_attachments": [{"type": "image", "description": "Chart graphic"}],
                },
                {
                    "id": "ts3",
                    "url": "https://truthsocial.com/@synth/posts/ts3",
                    "account": {"display_name": "Synth Account"},
                    "text": "",
                    "content": "<p></p>",
                    "signature": "WyJhbm9uOnN5bnRoIiwxLDBd",
                    "media_attachments": [{"type": "video", "description": None}],
                },
            ]
        },
        descriptor=ROUTE_BY_ID["truthsocial.posts"],
        requested_url="https://truthsocial.com/@synth",
        fetched_at=FIXED_NOW,
    )
    ts0, ts1, ts2 = ts.document.metadata["items"][:3]
    assert ts0["text"] == "STATES At noon" and ts0["author"] == "Synth Account"
    assert ts0["score"] == 10 and ts0["comments"] == 2 and ts0["shares"] == 3
    assert ts1["text"] == "Chart graphic"
    assert ts2["text"] == "[1 video attachment]"
    assert ts2["url"] == "https://truthsocial.com/@synth/posts/ts3"
    assert "WyJhbm9u" not in ts.document.content + json.dumps(ts.document.metadata)

    # Truth Social item/profile never leak opaque signature; TikTok keeps signature bio
    ts_item = _norm(
        "truthsocial.post",
        {
            "id": "ts3",
            "url": "https://truthsocial.com/@synth/posts/ts3",
            "account": {"display_name": "Synth Account"},
            "text": "",
            "content": "<p></p>",
            "signature": "WyJhbm9uOnN5bnRoIiwxLDBd",
            "media_attachments": [{"type": "video", "description": None}],
        },
        "https://truthsocial.com/@synth/posts/ts3",
    )
    assert ts_item.document.title == "[1 video attachment]"
    assert "WyJhbm9u" not in ts_item.document.content + json.dumps(ts_item.document.metadata)
    ts_prof = _norm(
        "truthsocial.profile",
        {"acct": "synth", "display_name": "Synth", "signature": "WyJhbm9uOnN5bnRoIiwxLDBd"},
        "https://truthsocial.com/@synth",
    )
    assert "WyJhbm9u" not in ts_prof.document.content + json.dumps(ts_prof.document.metadata)
    tt_prof = _norm(
        "tiktok.profile",
        {"user": {"uniqueId": "tt_bio", "nickname": "TT Bio", "signature": "Daily synth tips"}},
        "https://www.tiktok.com/@tt_bio",
    )
    assert "Daily synth tips" in tt_prof.document.content
    tt_fol = _norm(
        "tiktok.followers",
        {"followers": [{"uid": "u2", "nickname": "Fan", "signature": "Creator bio"}]},
        "https://www.tiktok.com/@tt_bio",
    )
    assert tt_fol.document.metadata["items"][0]["text"] == "Creator bio"
    tt_vid = _norm(
        "tiktok.video",
        {"aweme_detail": {"aweme_id": "v9", "signature": "TikTok item bio"}},
        "https://www.tiktok.com/@tt_bio/video/v9",
    )
    assert tt_vid.document.title == "TikTok item bio"
    assert clean_public_text("<p>STATES</p><p>At</p>") == "STATES At"
    assert clean_public_text("def f(a, b):\n    return a < b\n  - nested <3") == (
        "def f(a, b):\n    return a < b\n  - nested <3"
    )


def _norm(rid: str, payload: dict[str, Any], url: str) -> Any:
    return normalize_scrapecreators_fetch_response(
        payload, descriptor=ROUTE_BY_ID[rid], requested_url=url, fetched_at=FIXED_NOW
    )


def test_render_linkedin_and_reddit_remaining_routes() -> None:
    # LinkedIn profile: experience, education, recentPosts, articles + handle derived from /in/<h>
    long_post = "P" * 240
    li_prof = _norm(
        "linkedin.profile",
        {
            "name": "Synth Founder",
            "experience": [
                {"title": "Principal Eng", "company": {"name": "SynthCorp"}, "dates": "2023-Now"},
                {"companyName": "AlphaLabs", "startDate": "2020", "endDate": "2022"},
                {},
            ],
            "education": [
                {"school": {"name": "State Tech"}, "degree": "BS CS", "start_date": "2016"},
                {"schoolName": "Bootcamp", "member": {"startDate": 2018, "endDate": 2020}},
            ],
            "recentPosts": [
                {
                    "text": long_post,
                    "url": "https://www.linkedin.com/posts/synth-founder_1",
                    "datePublished": "2026-04-01",
                },
                {},
            ],
            "articles": [
                {
                    "title": "Scaling Pipelines",
                    "url": "https://www.linkedin.com/pulse/scaling-pipelines",
                    "publishedDate": "2026-03-15",
                }
            ],
        },
        "https://www.linkedin.com/in/synth-founder/",
    )
    assert li_prof.document.metadata["handle"] == "synth-founder"
    assert "- **Handle:** @synth-founder" in li_prof.document.content
    assert "## Experience" in li_prof.document.content
    assert "- Principal Eng at SynthCorp (2023-Now)" in li_prof.document.content
    assert "- AlphaLabs (2020 - 2022)" in li_prof.document.content
    assert "## Education" in li_prof.document.content
    assert "- State Tech — BS CS (2016)" in li_prof.document.content
    assert "- Bootcamp (2018 - 2020)" in li_prof.document.content
    assert "## Recent Posts" in li_prof.document.content
    assert "…](https://www.linkedin.com/posts/synth-founder_1) (2026-04-01)" in (
        li_prof.document.content
    )
    assert "## Articles" in li_prof.document.content
    assert (
        "- [Scaling Pipelines](https://www.linkedin.com/pulse/scaling-pipelines) (2026-03-15)"
        in (li_prof.document.content)
    )
    assert len(li_prof.document.metadata["experience"]) == 2
    assert len(li_prof.document.metadata["education"]) == 2

    # LinkedIn post: activityUrn/contentUrn ID, inline comments (reactionCount/date), dedup line 1
    li_post = _norm(
        "linkedin.post",
        {
            "activityUrn": "urn:li:activity:7100000001",
            "text": "Launch announcement\nSecond paragraph details.",
            "author": {"name": "Synth Author"},
            "comments": [
                {
                    "author": {"name": "Jane Synth"},
                    "text": "Great insights!",
                    "date": "2026-04-01",
                    "reactionCount": 7,
                }
            ],
        },
        "https://www.linkedin.com/posts/synth_7100000001",
    )
    assert li_post.document.metadata["id"] == "urn:li:activity:7100000001"
    assert li_post.document.title == "Launch announcement"
    assert li_post.document.content.count("Launch announcement") == 1
    assert "Second paragraph details." in li_post.document.content
    assert "- **Jane Synth** (7 pts · 2026-04-01): Great insights!" in li_post.document.content
    assert li_post.document.metadata["top_comments"][0]["score"] == 7
    assert li_post.document.metadata["top_comments"][0]["created_at"] == "2026-04-01"

    # Single-line auto-derived title is not duplicated; long (>120) line keeps full body
    li_one = _norm(
        "linkedin.post",
        {"contentUrn": "urn:li:ugcPost:99", "text": "Short standalone update"},
        "https://www.linkedin.com/posts/synth_99",
    )
    assert li_one.document.metadata["id"] == "urn:li:ugcPost:99"
    assert li_one.document.content.count("Short standalone update") == 1
    long_line = "L" * 150
    li_long = _norm(
        "linkedin.post",
        {"text": long_line},
        "https://www.linkedin.com/posts/synth_100",
    )
    assert long_line in li_long.document.content

    # LinkedIn company_posts: datePublished, clickable link, flattened newlines, explicit ellipsis
    over_300 = "Line one\nLine two " + ("word " * 70)
    li_cp = _norm(
        "linkedin.company_posts",
        {
            "posts": [
                {
                    "id": "cp1",
                    "text": over_300,
                    "datePublished": "2026-04-10",
                    "url": "https://www.linkedin.com/posts/acme_cp1",
                }
            ]
        },
        "https://www.linkedin.com/company/acme",
    )
    bullets = [ln for ln in li_cp.document.content.splitlines() if ln.startswith("- Line one")]
    assert len(bullets) == 1
    assert "Line one Line two" in bullets[0]
    assert "… (2026-04-10 · [link](https://www.linkedin.com/posts/acme_cp1))" in bullets[0]

    # LinkedIn company: employeeCount, size, founded (int & dict), type, slogan, lists
    li_co = _norm(
        "linkedin.company",
        {
            "name": "Synth Systems",
            "employeeCount": 420,
            "size": "201-500",
            "founded": {"year": 2018},
            "type": "Privately Held",
            "slogan": "Build faster",
            "similarPages": [
                {"name": "PeerCo", "headline": "Cloud Infra"},
                {"name": "SameTitle", "title": "SameTitle"},
                {},
            ],
            "employees": [{"fullName": "Alex Dev", "headline": "CTO"}],
            "posts": [
                {
                    "title": "Q1 Update",
                    "url": "https://www.linkedin.com/posts/synth_q1",
                    "datePublished": "2026-03-31",
                }
            ],
        },
        "https://www.linkedin.com/company/synth-systems",
    )
    meta = li_co.document.metadata
    assert meta["employee_count"] == 420 and meta["company_size"] == "201-500"
    assert meta["founded"] == "2018" and meta["company_type"] == "Privately Held"
    assert meta["slogan"] == "Build faster" and meta["similar_pages_count"] == 3
    assert "- PeerCo (Cloud Infra)" in li_co.document.content
    assert "- Alex Dev (CTO)" in li_co.document.content
    assert "- [Q1 Update](https://www.linkedin.com/posts/synth_q1) (2026-03-31)" in (
        li_co.document.content
    )
    li_co_min = _norm(
        "linkedin.company",
        {"name": "MinCo", "founded": "2019", "posts": []},
        "https://www.linkedin.com/company/minco",
    )
    assert li_co_min.document.metadata["founded"] == "2019"

    # Reddit profile: total_karma when link/comment karma are null + created_utc ISO
    rd_prof = _norm(
        "reddit.profile",
        {
            "name": "synth_redditor",
            "link_karma": None,
            "comment_karma": None,
            "total_karma": 2468,
            "created_utc": 1700000000,
        },
        "https://www.reddit.com/user/synth_redditor",
    )
    assert "- **Total Karma:** 2468" in rd_prof.document.content
    assert "- **Created:** 2023-11-14T22:13:20Z" in rd_prof.document.content
    assert rd_prof.document.metadata["total_karma"] == 2468
    assert rd_prof.document.metadata["created_at"] == "2023-11-14T22:13:20Z"
    rd_str_ts = _norm(
        "reddit.profile",
        {"name": "str_ts", "creation_time": "2024-05-01"},
        "https://www.reddit.com/user/str_ts",
    )
    assert rd_str_ts.document.metadata["created_at"] == "2024-05-01"


def test_render_twitch_kick_rumble_snapchat_remaining_routes() -> None:
    # Twitch schedule: channel.schedule.segments w/ labels, category, [Cancelled], empty fallback
    tw_sch = _norm(
        "twitch.schedule",
        {
            "channel": {
                "displayName": "SynthCaster",
                "schedule": {
                    "segments": [
                        {
                            "id": "s1",
                            "startAt": "2026-04-20T18:00:00Z",
                            "endAt": "2026-04-20T20:00:00Z",
                            "title": "Code Jam",
                            "category": {"name": "Software"},
                            "isCancelled": False,
                        },
                        {
                            "id": "s2",
                            "startAt": "2026-04-21T18:00:00Z",
                            "title": "",
                            "categories": [{"name": "Chess"}],
                            "isCancelled": True,
                        },
                    ]
                },
            }
        },
        "https://www.twitch.tv/synthcaster/schedule",
    )
    assert "No items returned." not in tw_sch.document.content
    assert tw_sch.document.title == "SynthCaster Schedule"
    assert "2026-04-20T18:00:00Z - 2026-04-20T20:00:00Z: Code Jam [Software]" in (
        tw_sch.document.content
    )
    assert "[Cancelled] 2026-04-21T18:00:00Z [Chess]" in tw_sch.document.content
    assert tw_sch.document.metadata["items"][0]["published_at"] == "2026-04-20T18:00:00Z"
    assert tw_sch.document.metadata["items"][0]["category"] == "Software"
    assert tw_sch.document.metadata["items"][1]["is_cancelled"] is True
    tw_empty = _norm("twitch.schedule", {"channel": {}}, "https://www.twitch.tv/empty/schedule")
    assert "No items returned." in tw_empty.document.content

    # Twitch clip: nested data.clip + viewCount + broadcaster
    tw_clip = _norm(
        "twitch.clip",
        {
            "data": {
                "clip": {
                    "id": "cl1",
                    "title": "Boss Clear",
                    "viewCount": 9876,
                    "broadcaster": {"displayName": "SynthPro", "login": "synthpro"},
                    "url": "https://clips.twitch.tv/BossClear",
                }
            }
        },
        "https://clips.twitch.tv/BossClear",
    )
    assert tw_clip.document.metadata["author"] == "SynthPro"
    assert tw_clip.document.metadata["views"] == 9876
    assert str(tw_clip.document.url) == "https://clips.twitch.tv/BossClear"

    # Twitch videos: nested pageInfo.endCursor & hasNextPage terminal handling
    assert ROUTE_BY_ID["twitch.videos"].cursor is None
    paged_tw_videos = replace(ROUTE_BY_ID["twitch.videos"], cursor=CursorSpec("cursor"))
    assert (
        extract_next_cursor(
            {"videos": [], "pageInfo": {"hasNextPage": True, "endCursor": "eyCur1"}},
            paged_tw_videos,
        )
        == "eyCur1"
    )
    assert (
        extract_next_cursor(
            {"videos": [], "pageInfo": {"hasNextPage": False, "endCursor": "eyCur2"}},
            paged_tw_videos,
        )
        is None
    )

    # Kick video, clip, live (online + offline)
    kk_vid = _norm(
        "kick.video",
        {
            "video": {
                "id": "kv1",
                "session_title": "VOD Run",
                "channel_slug": "synthkick",
                "views": 900,
                "url": "https://kick.com/synthkick/videos/kv1",
            }
        },
        "https://kick.com/synthkick/videos/kv1",
    )
    assert kk_vid.document.title == "VOD Run"
    assert kk_vid.document.metadata["author"] == "synthkick"
    assert kk_vid.document.metadata["views"] == 900

    kk_clip = _norm(
        "kick.clip",
        {
            "clip": {
                "id": "kc1",
                "title": "Clutch Play",
                "likes_count": 55,
                "views": 800,
                "channel": {"slug": "kickpro"},
                "url": "https://kick.com/kickpro/clips/kc1",
            }
        },
        "https://kick.com/kickpro/clips/kc1",
    )
    assert kk_clip.document.metadata["likes"] == 55
    assert kk_clip.document.metadata["author"] == "kickpro"

    kk_on = _norm(
        "kick.live",
        {
            "channel": "synthlive",
            "is_live": True,
            "livestream": {
                "session_title": "Rank Push",
                "viewer_count": 1200,
                "categories": [{"name": "Chess"}],
            },
        },
        "https://kick.com/synthlive",
    )
    assert kk_on.document.title == "Rank Push"
    assert kk_on.document.metadata["is_live"] is True
    assert kk_on.document.metadata["status"] == "Live"
    assert kk_on.document.metadata["category"] == "Chess"
    assert kk_on.document.metadata["views"] == 1200

    kk_off = _norm(
        "kick.live",
        {"channel": "synthlive", "is_live": False, "livestream": None},
        "https://kick.com/synthlive",
    )
    assert kk_off.document.metadata["is_live"] is False
    assert kk_off.document.metadata["status"] == "Offline"
    assert "synthlive is currently offline." in kk_off.document.content

    # Rumble video: publishedAt surfaced cleanly
    rm_vid = _norm(
        "rumble.video",
        {"id": "rv1", "title": "Synth Clip", "publishedAt": "2026-04-02T10:00:00Z"},
        "https://rumble.com/v1-synth.html",
    )
    assert rm_vid.document.metadata["published_at"] == "2026-04-02T10:00:00Z"
    assert "- **Published / Schedule:** 2026-04-02T10:00:00Z" in rm_vid.document.content

    # Snapchat spotlight, comments (threadedReplyCount + reactCounts variants), profile websiteUrl
    sn_sp = _norm(
        "snapchat.spotlight",
        {
            "spotlight": {
                "id": "sp1",
                "title": "Trick Shot",
                "viewCount": 5400,
                "uploadDateMs": "1700000000000",
                "creator": {"personCreator": {"name": "SnapStar"}},
            }
        },
        "https://www.snapchat.com/spotlight/sp1",
    )
    assert sn_sp.document.metadata["author"] == "SnapStar"
    assert sn_sp.document.metadata["views"] == 5400
    assert sn_sp.document.metadata["published_at"] == "2023-11-14T22:13:20Z"

    sn_cm = _norm(
        "snapchat.comments",
        {
            "replies": [
                {
                    "id": "r1",
                    "replyText": "Awesome!",
                    "replyPosterDisplayName": "SnapOne",
                    "threadedReplyCount": 4,
                    "reactCounts": {"total": 12},
                },
                {
                    "id": "r2",
                    "replyText": "Nice!",
                    "replyPosterDisplayName": "SnapTwo",
                    "reactCounts": {"fire": 3, "heart": 2},
                },
                {
                    "id": "r3",
                    "replyText": "Cool!",
                    "replyPosterDisplayName": "SnapThree",
                    "reactCounts": 9,
                },
                {
                    "id": "r4",
                    "replyText": "Zero!",
                    "replyPosterDisplayName": "SnapFour",
                    "reactCounts": {},
                },
                {
                    "id": "r5",
                    "replyText": "List shape!",
                    "replyPosterDisplayName": "SnapFive",
                    "reactCounts": [
                        {"reactTypeId": 1, "reactCount": 829},
                        {"reactTypeId": 2, "reactCount": 11},
                    ],
                },
            ]
        },
        "https://www.snapchat.com/spotlight/sp1",
    )
    assert "- **SnapOne** (12 pts · 4 replies): Awesome!" in sn_cm.document.content
    assert "- **SnapFive** (840 pts): List shape!" in sn_cm.document.content
    assert [c.get("score") for c in sn_cm.document.metadata["comments"]] == [12, 5, 9, None, 840]
    assert sn_cm.document.metadata["comments"][0]["reply_count"] == 4

    sn_prof = _norm(
        "snapchat.profile",
        {"userProfile": {"username": "snapdev", "websiteUrl": "https://synth.example/snap"}},
        "https://www.snapchat.com/add/snapdev",
    )
    assert sn_prof.document.metadata["website"] == "https://synth.example/snap"
    assert "- **Website:** https://synth.example/snap" in sn_prof.document.content


def test_render_github_pinterest_media_linkme_amazon_soundcloud() -> None:
    # GitHub activity, contributions, trending_developers, repository & repositories
    gh_act = _norm(
        "github.activity",
        {
            "activity": [
                {
                    "summary": "Pushed 3 commits",
                    "details": ["fix parser", {"repository": "synth/repo", "commits": 3}, {}],
                },
                {},
            ]
        },
        "https://github.com/synthdev",
    )
    assert "No items returned." not in gh_act.document.content
    assert "Pushed 3 commits — fix parser; synth/repo (3)" in gh_act.document.content

    gh_con = _norm(
        "github.contributions",
        {
            "username": "synthdev",
            "contributions": {
                "total_contributions": 412,
                "days": [
                    {"date": "2026-04-01", "contribution_count": 5},
                    {"date": "2026-04-02", "contribution_count": 0},
                ],
            },
        },
        "https://github.com/synthdev",
    )
    assert "- **Total Contributions:** 412" in gh_con.document.content
    assert "- **Active Days:** 1 / 2" in gh_con.document.content
    assert "412 total contributions — 1 / 2 active days" in gh_con.document.content

    gh_con_sum = _norm(
        "github.contributions",
        {"contributions": [{"date": "2026-04-01", "contributionCount": 4}]},
        "https://github.com/synthdev",
    )
    assert gh_con_sum.document.metadata["total_contributions"] == 4

    gh_dev = _norm(
        "github.trending_developers",
        {
            "developers": [
                {
                    "name": "Ada Synth",
                    "username": "adasynth",
                    "url": "https://github.com/adasynth",
                    "popular_repository": {"name": "fast-kit", "description": "Zero-copy lib"},
                },
                {"name": "dev2", "username": "dev2"},
            ]
        },
        "https://github.com/trending/developers",
    )
    assert (
        "- Ada Synth (@adasynth) — fast-kit: Zero-copy lib ([link](https://github.com/adasynth))"
        in gh_dev.document.content
    )

    gh_repo = _norm(
        "github.repository",
        {
            "repository": {
                "name": "poly-synth",
                "stars_count": 320,
                "forks_count": 45,
                "language": "Python",
            }
        },
        "https://github.com/synth/poly-synth",
    )
    assert gh_repo.document.metadata["likes"] == 320
    assert gh_repo.document.metadata["forks"] == 45
    assert gh_repo.document.metadata["language"] == "Python"

    gh_repos = _norm(
        "github.repositories",
        {
            "repositories": [
                {
                    "name": "poly-synth",
                    "stars_count": 120,
                    "forks_count": 15,
                    "language": "Python",
                    "url": "https://github.com/synth/poly-synth",
                }
            ]
        },
        "https://github.com/synth?tab=repositories",
    )
    assert "Python · 120 stars · 15 forks · [link](https://github.com/synth/poly-synth)" in (
        gh_repos.document.content
    )

    # Pinterest topic & pin
    pin_top = _norm(
        "pinterest.topic",
        {
            "search_count": "12k",
            "pins": [{"id": "p1", "title": "Minimal Desk"}],
            "refinements": ["wood desk", {"title": "standing desk"}],
        },
        "https://www.pinterest.com/ideas/desk/123/",
    )
    assert "- **Search Count:** 12k" in pin_top.document.content
    assert "## Pins" in pin_top.document.content and "## Refinements" in pin_top.document.content
    assert "- wood desk" in pin_top.document.content

    pin_item = _norm(
        "pinterest.pin",
        {
            "id": "YmFzZTY0",
            "entityId": "99887766",
            "title": "Synth Grid",
            "shareCount": 0,
            "aggregatedPinData": {"aggregatedStats": {"saves": 240}},
            "board": {"name": "Synth UI"},
            "link": "https://synth.example/guide",
            "images": {"orig": {"url": "https://i.pinimg.com/orig.jpg"}},
        },
        "https://www.pinterest.com/pin/99887766/",
    )
    assert pin_item.document.metadata["id"] == "99887766"
    assert pin_item.document.metadata["saves"] == 240
    assert pin_item.document.metadata["board"] == "Synth UI"
    assert pin_item.document.metadata["link"] == "https://synth.example/guide"
    assert pin_item.document.metadata["image_count"] == 1
    pin_list_imgs = _norm(
        "pinterest.pin",
        {"entityId": "11", "title": "Multi", "images": [{}, {}]},
        "https://www.pinterest.com/pin/11/",
    )
    assert pin_list_imgs.document.metadata["image_count"] == 2

    # Spotify artist (topTracks + discography.albums plain-list/wrapped/fallbacks) & track
    sp_art = _norm(
        "spotify.artist",
        {
            "profile": {"name": "Synth Wave", "biography": {"text": "Electronic duo."}},
            "stats": {"followers": 5000, "monthlyListeners": 88000},
            "discography": {
                "topTracks": [{"track": {"id": "t1", "name": "Midnight", "playcount": "1200000"}}],
                "albums": [
                    {
                        "id": "alb1",
                        "name": "Neon Horizons",
                        "type": "ALBUM",
                        "uri": "spotify:album:alb1",
                        "label": "Synth Records",
                        "date": {"day": 1, "month": 1, "year": 2024, "precision": "DAY"},
                        "tracks": {"totalCount": 12},
                        "sharingInfo": {
                            "shareId": "sh1",
                            "shareUrl": "https://open.spotify.com/album/alb1",
                        },
                    },
                    {
                        "id": "alb2",
                        "name": "Solo Cut",
                        "uri": "spotify:album:alb2",
                        "date": {"month": 5, "year": 2025, "precision": "MONTH"},
                        "tracks": {"totalCount": 1},
                    },
                    {
                        "id": "alb3",
                        "name": "Archive",
                        "date": {"year": 2020},
                    },
                    {},
                ],
            },
        },
        "https://open.spotify.com/artist/a1",
    )
    assert "Electronic duo." in sp_art.document.content
    assert "- **Monthly Listeners:** 88000" in sp_art.document.content
    assert "- Midnight (1,200,000 plays)" in sp_art.document.content
    assert "## Albums" in sp_art.document.content
    assert (
        "- [Neon Horizons](https://open.spotify.com/album/alb1) (2024-01-01 · 12 tracks)"
        in sp_art.document.content
    )
    assert (
        "- [Solo Cut](https://open.spotify.com/album/alb2) (2025-05 · 1 track)"
        in sp_art.document.content
    )
    assert "- Archive (2020)" in sp_art.document.content
    assert sp_art.document.metadata["albums"] == [
        {
            "id": "alb1",
            "name": "Neon Horizons",
            "release_date": "2024-01-01",
            "track_count": 12,
            "url": "https://open.spotify.com/album/alb1",
        },
        {
            "id": "alb2",
            "name": "Solo Cut",
            "release_date": "2025-05",
            "track_count": 1,
            "url": "https://open.spotify.com/album/alb2",
        },
        {"id": "alb3", "name": "Archive", "release_date": "2020"},
    ]

    sp_art_wrapped = _norm(
        "spotify.artist",
        {
            "profile": {"name": "Wrapped Act"},
            "discography": {
                "albums": [],
                "popularReleasesAlbums": {
                    "items": [
                        {
                            "name": "Popular LP",
                            "date": {"isoString": "2023-08-15T00:00:00Z"},
                            "uri": "spotify:album:pop1",
                        }
                    ]
                },
            },
        },
        "https://open.spotify.com/artist/a2",
    )
    assert "- [Popular LP](https://open.spotify.com/album/pop1) (2023-08-15T00:00:00Z)" in (
        sp_art_wrapped.document.content
    )
    sp_art_top_albums = _norm(
        "spotify.artist",
        {
            "profile": {"name": "Top Albums Act"},
            "albums": [{"title": "Legacy LP", "release_date": "2021-04-02", "track_count": 8}],
        },
        "https://open.spotify.com/artist/a3",
    )
    assert "- Legacy LP (2021-04-02 · 8 tracks)" in sp_art_top_albums.document.content
    assert sp_art_top_albums.document.metadata["albums"] == [
        {"name": "Legacy LP", "release_date": "2021-04-02", "track_count": 8}
    ]

    # PR #400 polish: year bounds, unsafe shareUrl, multiline name, negative/empty tracks
    sp_edge = _norm(
        "spotify.artist",
        {
            "profile": {"name": "Edge Act"},
            "discography": {
                "albums": [
                    {
                        "id": 42,
                        "name": "Line 1\nLine 2",
                        "date": {"year": 0, "isoString": "2022-06-01"},
                        "tracks": {},
                        "total_tracks": 7,
                        "sharingInfo": {"shareUrl": "http://127.0.0.1/bad"},
                        "url": "https://open.spotify.com/album/safe_fb",
                    },
                    {
                        "id": "alb_neg",
                        "name": "Neg Tracks",
                        "date": {"year": -5},
                        "tracks": {"totalCount": -3},
                        "url": "javascript:alert(1)",
                        "uri": "spotify:album:uri_fb",
                    },
                ]
            },
        },
        "https://open.spotify.com/artist/a4",
    )
    assert "- [Line 1 Line 2](https://open.spotify.com/album/safe_fb) (2022-06-01 · 7 tracks)" in (
        sp_edge.document.content
    )
    assert "- [Neg Tracks](https://open.spotify.com/album/uri_fb)" in sp_edge.document.content
    assert sp_edge.document.metadata["albums"] == [
        {
            "id": "42",
            "name": "Line 1 Line 2",
            "release_date": "2022-06-01",
            "track_count": 7,
            "url": "https://open.spotify.com/album/safe_fb",
        },
        {
            "id": "alb_neg",
            "name": "Neg Tracks",
            "url": "https://open.spotify.com/album/uri_fb",
        },
    ]

    sp_trk = _norm(
        "spotify.track",
        {"id": "t2", "name": "Pulse", "firstArtist": [{"profile": {"name": "Synth List"}}]},
        "https://open.spotify.com/track/t2",
    )
    assert sp_trk.document.metadata["author"] == "Synth List"

    # Apple Music artist, album, track (data wrapper)
    am_art = _norm(
        "apple_music.artist",
        {
            "data": {
                "name": "Synth Composer",
                "editorial_notes": {"standard": "Ambient pioneer."},
                "top_songs": [
                    {"title": "Dawn", "duration_ms": 239700},
                    {"title": "Short", "duration_ms": 59500},
                    {"title": "Huge", "duration_ms": 10**400},
                ],
                "albums": [{"title": "Horizons", "url": "https://music.apple.com/us/album/h/1"}],
            }
        },
        "https://music.apple.com/us/artist/synth/1",
    )
    assert "Ambient pioneer." in am_art.document.content
    assert "- Dawn (4:00)" in am_art.document.content
    assert "- Short (1:00)" in am_art.document.content
    assert "- [Horizons](https://music.apple.com/us/album/h/1)" in am_art.document.content

    am_alb = _norm(
        "apple_music.album",
        {
            "data": {
                "title": "Horizons",
                "artist_name": "Synth Composer",
                "editorial_notes": "Warm synths.",
                "release_date": "2026-01-10",
                "tracks": [{"name": "Track 1", "duration_ms": 180000}],
            }
        },
        "https://music.apple.com/us/album/horizons/1",
    )
    assert am_alb.document.metadata["author"] == "Synth Composer"
    assert (
        "Warm synths." in am_alb.document.content and "- Track 1 (3:00)" in am_alb.document.content
    )

    am_trk = _norm(
        "apple_music.track",
        {
            "data": {
                "title": "Dawn",
                "artist_name": "Synth Composer",
                "album_name": "Horizons",
                "duration_ms": 215000,
            }
        },
        "https://music.apple.com/us/song/dawn/2",
    )
    assert "- **Duration:** 3:35" in am_trk.document.content
    assert am_trk.document.metadata["duration_ms"] == 215000

    # Kwai profile, posts, post (data wrapper)
    kw_p = _norm(
        "kwai.profile",
        {"data": {"kwai_id": "kw_synth", "user_name": "Kwai Synth"}},
        "https://www.kwai.com/@kw_synth",
    )
    assert kw_p.document.title == "Kwai Synth" and kw_p.document.metadata["handle"] == "kw_synth"
    kw_posts = _norm(
        "kwai.posts",
        {"data": {"feeds": [{"id": "k1", "caption": "Kwai clip"}]}},
        "https://www.kwai.com/@kw_synth",
    )
    assert "- Kwai clip" in kw_posts.document.content
    kw_post = _norm(
        "kwai.post",
        {"data": {"id": "k1", "caption": "Single kwai", "url": "https://www.kwai.com/video/k1"}},
        "https://www.kwai.com/video/k1",
    )
    assert kw_post.document.metadata["id"] == "k1"

    # Linkme link_in_bio: unwrap profile + webLinks[].links[].linkValue, STRICTLY omit infoLinks!
    lm = _norm(
        "linkme.link_in_bio",
        {
            "profile": {"username": "synthcreator", "bio": "Public links"},
            "webLinks": [
                {
                    "title": "Social",
                    "links": [
                        {"title": "Portfolio", "linkValue": "https://synth.example/work"},
                        {"title": "BadMail", "linkValue": "mailto:bad@synth.example"},
                    ],
                },
                {"title": "Direct", "linkValue": "https://synth.example/blog"},
            ],
            "infoLinks": [
                {"title": "Email", "linkValue": "private-secret@synth.example"},
                {"title": "Phone", "linkValue": "+1-555-019-9999"},
                {"title": "Private", "linkValue": "https://private-contact.example/secret"},
            ],
        },
        "https://link.me/synthcreator",
    )
    assert "- [Portfolio](https://synth.example/work)" in lm.document.content
    assert "- [Direct](https://synth.example/blog)" in lm.document.content
    lm_dump = lm.document.content + json.dumps(lm.document.metadata)
    for forbidden in (
        "private-secret@synth.example",
        "555-019-9999",
        "private-contact.example",
        "bad@synth.example",
        "infoLinks",
        "infolinks",
    ):
        assert forbidden not in lm_dump

    # Amazon shop: combine ALL non-empty sections (videos, lists, curations, trendingPicks)
    amz = _norm(
        "amazon.shop",
        {
            "videos": [{"id": "v1", "title": "Demo Video"}],
            "lists": [{"id": "l1", "title": "Desk Setup"}],
            "curations": [{"id": "c1", "title": "Studio Gear"}],
            "trendingPicks": [{"id": "t1", "title": "Top Mic"}],
        },
        "https://www.amazon.com/shop/synthcreator",
    )
    for heading in ("## Videos", "## Lists", "## Curations", "## Trending Picks"):
        assert heading in amz.document.content
    assert amz.document.metadata["item_count"] == 4

    # SoundCloud: likes_count and playback_count across track, artist, artist_tracks
    sc_trk = _norm(
        "soundcloud.track",
        {"id": "sc1", "title": "Beat", "likes_count": 88, "playback_count": 4321},
        "https://soundcloud.com/synth/beat",
    )
    assert sc_trk.document.metadata["likes"] == 88 and sc_trk.document.metadata["views"] == 4321
    sc_art = _norm(
        "soundcloud.artist",
        {"username": "synthdj", "likes_count": 210, "track_count": 14},
        "https://soundcloud.com/synthdj",
    )
    assert (
        sc_art.document.metadata["likes"] == 210 and sc_art.document.metadata["posts_count"] == 14
    )
    sc_trks = _norm(
        "soundcloud.artist_tracks",
        {"tracks": [{"id": "st1", "title": "Loop", "likes_count": 33, "playback_count": 1500}]},
        "https://soundcloud.com/synthdj/tracks",
    )
    assert "1,500 plays" in sc_trks.document.content
    assert sc_trks.document.metadata["items"][0]["score"] == 33
    assert sc_trks.document.metadata["items"][0]["plays"] == 1500


def test_audit_regressions_timestamps_tokens_handles_urns_and_openapi_fields() -> None:
    # 1. Instagram integer created_at & YouTube publishedTime comment timestamps
    ig_cm = _norm(
        "instagram.comments",
        {"comments": [{"id": "c1", "text": "Nice!", "created_at": 1797300000}]},
        "https://www.instagram.com/p/SYNTH01/",
    )
    assert ig_cm.document.metadata["comments"][0]["created_at"] == "2026-12-15T02:00:00Z"
    yt_cm = _norm(
        "youtube.comments",
        {"comments": [{"id": "y1", "content": "Helpful", "publishedTime": "2026-12-15T10:00:00Z"}]},
        "https://www.youtube.com/watch?v=SYNTH01",
    )
    assert yt_cm.document.metadata["comments"][0]["created_at"] == "2026-12-15T10:00:00Z"

    # 2. Bluesky author.handle validation rejects traversal, slashes, whitespace, and [REDACTED]
    bsky = _norm(
        "bluesky.posts",
        {
            "feed": [
                {
                    "uri": "at://did:plc:ok/app.bsky.feed.post/3kvalid",
                    "author": {"handle": "did:plc:abc123"},
                    "record": {"text": "Valid DID"},
                },
                {
                    "uri": "at://did:plc:bad/app.bsky.feed.post/3kbad1",
                    "author": {"handle": "evil/../admin"},
                    "record": {"text": "Bad traversal"},
                },
                {
                    "uri": "at://did:plc:bad/app.bsky.feed.post/3kbad2",
                    "author": {"handle": "user@example.com"},
                    "record": {"text": "Redacted email"},
                },
                {
                    "uri": "at://did:plc:bad/app.bsky.feed.post/3kbad3",
                    "author": {"handle": "bad handle"},
                    "record": {"text": "Whitespace"},
                },
                {
                    "uri": "at://did:plc:other/app.bsky.actor.profile/self",
                    "author": {"handle": "ok.bsky.social"},
                    "record": {"text": "Non-post URI"},
                },
            ]
        },
        "https://bsky.app/profile/synth.bsky.social",
    )
    items = bsky.document.metadata["items"]
    assert items[0]["url"] == "https://bsky.app/profile/did:plc:abc123/post/3kvalid"
    assert all("url" not in it for it in items[1:])

    # 3. _opaque_token accepts int feedback_id and fails closed without mutating sensitive/bad strs
    fb_cm = _norm(
        "facebook.comments",
        {
            "feedback_id": 9900000000003030,
            "comments": [
                {
                    "id": "c1",
                    "text": "Valid int + numeric str",
                    "feedback_id": 9900000000003030,
                    "expansion_token": "tok_ok_123",
                },
                {
                    "id": "c2",
                    "text": "Sensitive / angle / control / bool tokens dropped",
                    "feedback_id": True,
                    "expansion_token": "tok-secret@example.com-end",
                    "repliesContinuationToken": "tok<script>1",
                    "replies": {"more": {"has_more": True, "cursor": "bad\ncursor"}},
                },
            ],
        },
        "https://www.facebook.com/acme/posts/1",
    )
    assert fb_cm.document.metadata["feedback_id"] == "9900000000003030"
    c0, c1 = fb_cm.document.metadata["comments"][:2]
    assert c0["feedback_id"] == "9900000000003030" and c0["expansion_token"] == "tok_ok_123"
    for k in ("feedback_id", "expansion_token", "repliesContinuationToken", "reply_cursor"):
        assert k not in c1
    assert "[REDACTED]" not in json.dumps(fb_cm.document.metadata)

    # 4. linkedin.profile rejects URL-encoded CRLF Markdown heading injection & non-/in/ URLs
    li_crlf = _norm(
        "linkedin.profile",
        {"name": "Alice Dev"},
        "https://www.linkedin.com/in/alice%0D%0A%23%20Injected",
    )
    assert "handle" not in li_crlf.document.metadata
    assert "# Injected" not in li_crlf.document.content
    li_non_in = _norm(
        "linkedin.profile",
        {"name": "Pub Dev"},
        "https://www.linkedin.com/pub/alice",
    )
    assert "handle" not in li_non_in.document.metadata

    # 5. linkedin.post preserves Luhn-passing activityUrn / contentUrn in metadata["id"]
    for urn in (
        "urn:li:activity:9900000000000001018",
        "urn:li:ugcPost:9900000000000001018",
    ):
        key = "activityUrn" if "activity" in urn else "contentUrn"
        li_u = _norm(
            "linkedin.post",
            {key: urn, "description": "Launch"},
            "https://www.linkedin.com/posts/synth_1",
        )
        assert li_u.document.metadata["id"] == urn
    assert "text" not in bound_public_metadata({"text": "urn:li:activity:9900000000000001018"})

    # 6. format_duration_ms guards non-int / NaN / Inf / bool / negative inputs safely
    for bad in (None, True, False, -1, 1.5, float("nan"), float("inf"), "1000"):
        assert format_duration_ms(bad) is None
    assert format_duration_ms(239700) == "4:00"

    # 7. pinterest.pin empty dict images / imageSpec_orig yields no image_count
    pin_empty = _norm(
        "pinterest.pin",
        {"entityId": "12", "title": "Empty", "images": {}, "imageSpec_orig": {}},
        "https://www.pinterest.com/pin/12/",
    )
    assert "image_count" not in pin_empty.document.metadata

    # 8. OpenAPI field-loss: SoundCloud permalink_url + int id, Apple Music album,
    #    Snapchat llmTitle + snapId, GitHub/Kwai int id + control-char id skip, Linkme faceValue
    sc_trks = _norm(
        "soundcloud.artist_tracks",
        {"tracks": [{"id": 7788, "title": "Loop", "permalink_url": "https://soundcloud.com/a/l1"}]},
        "https://soundcloud.com/a/tracks",
    )
    assert sc_trks.document.metadata["items"][0]["id"] == "7788"
    assert sc_trks.document.metadata["items"][0]["url"] == "https://soundcloud.com/a/l1"

    am_trk = _norm(
        "apple_music.track",
        {"data": {"title": "Dawn", "album": "Horizons", "duration_ms": 180000}},
        "https://music.apple.com/us/song/dawn/1",
    )
    assert am_trk.document.metadata["album"] == "Horizons"
    assert "- **Album:** Horizons" in am_trk.document.content

    sn_sp = _norm(
        "snapchat.spotlight",
        {"spotlight": {"snapId": "snap_42", "llmTitle": "Trick Shot", "description": "Details."}},
        "https://www.snapchat.com/spotlight/sp1",
    )
    assert sn_sp.document.title == "Trick Shot" and sn_sp.document.metadata["id"] == "snap_42"

    kw_int = _norm(
        "kwai.profile",
        {"data": {"id": 9001, "handle": "kw_int"}},
        "https://www.kwai.com/@kw_int",
    )
    assert kw_int.document.metadata["id"] == "9001"
    gh_int = _norm(
        "github.repository",
        {"repository": {"id": 555, "name": "demo", "url": "https://github.com/a/demo"}},
        "https://github.com/a/demo",
    )
    assert gh_int.document.metadata["id"] == "555"
    bad_id = _norm(
        "github.repository",
        {"repository": {"id": "bad\nid", "name": "demo"}},
        "https://github.com/a/demo",
    )
    assert "id" not in bad_id.document.metadata

    lm_fv = _norm(
        "linkme.link_in_bio",
        {
            "profile": {
                "username": "synth",
                "webLinks": [
                    {"links": [{"faceValue": "Portfolio", "linkValue": "https://synth.example/p"}]}
                ],
            }
        },
        "https://link.me/synth",
    )
    assert "- [Portfolio](https://synth.example/p)" in lm_fv.document.content
