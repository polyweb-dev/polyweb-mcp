"""Pure ScrapeCreators Fetch URL dispatch and single-request wire builder.

Normalizes public social/commerce URLs, handles, post IDs, channels, videos,
repositories, and profile aliases across all 164 enabled Fetch routes (plus the
JSON POST overflow fallback on ``/v1/reddit/post/comments``). Performs zero I/O
and never obtains a missing ID through a hidden lookup.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Final
from urllib.parse import SplitResult, parse_qs, urlsplit, urlunsplit

from polyweb.adapters._scrapecreators_support import (
    ScrapeCreatorsWireRequest,
    build_wire_request,
    canonicalize_public_url,
)
from polyweb.models.contracts import FetchRequest
from polyweb.models.scrapecreators.descriptor import (
    ScrapeCreatorsCacheMaxAge,
    ScrapeCreatorsRouteDescriptor,
)
from polyweb.models.scrapecreators.options import ScrapeCreatorsFetchOptions, resolve_fetch_route
from polyweb.models.scrapecreators.url_matchers import (
    _EXPLICIT_ANCHOR_OPTS,
    _TWITCH_RESERVED,
    infer_default_fetch_resource,
    validate_raw_fetch_url,
)

__all__ = ["build_scrapecreators_fetch_request", "override_scrapecreators_cache_max_age"]

_UNSET: Final[object] = object()
_CACHE_MAX_AGE_OVERRIDE: ContextVar[object] = ContextVar(
    "scrapecreators_cache_max_age_override", default=_UNSET
)


@contextmanager
def override_scrapecreators_cache_max_age(
    value: ScrapeCreatorsCacheMaxAge | None,
) -> Generator[None]:
    """Override or strip ``cache_max_age`` on wire Fetch requests without mutating them."""
    token = _CACHE_MAX_AGE_OVERRIDE.set(value)
    try:
        yield
    finally:
        _CACHE_MAX_AGE_OVERRIDE.reset(token)


_TWITTER_RESERVED: Final[frozenset[str]] = frozenset(
    {"i", "home", "explore", "search", "notifications", "messages", "settings", "intent", "share"}
)
_INSTAGRAM_RESERVED: Final[frozenset[str]] = frozenset(
    {"p", "reel", "reels", "tv", "stories", "explore", "accounts", "direct"}
)
_THREADS_RESERVED: Final[frozenset[str]] = frozenset(
    {"search", "explore", "login", "post", "posts"}
)
_FACEBOOK_NON_PROFILE_HEADS: Final[frozenset[str]] = frozenset(
    {
        "ads",
        "answers",
        "events",
        "groups",
        "marketplace",
        "permalink.php",
        "reel",
        "share",
        "story.php",
        "watch",
    }
)
_FACEBOOK_PROFILE_TABS: Final[frozenset[str]] = frozenset(
    {"posts", "reels", "videos", "photos", "events", "about"}
)
_GITHUB_RESERVED: Final[frozenset[str]] = frozenset(
    {"trending", "explore", "topics", "orgs", "settings", "search", "marketplace", "login", "join"}
)
_PINTEREST_RESERVED: Final[frozenset[str]] = frozenset(
    {"pin", "ideas", "search", "settings", "today"}
)
_CLIP_ID_SUFFIX_RE: Final[re.Pattern[str]] = re.compile(r"(?:^|-)(\d+)$")

_PARENT_DEFAULT_RESOURCE: Final[dict[str, str]] = {
    "cosmos.cluster_posts": "cluster",
    "facebook.ad_transcript": "ad",
    "facebook.comments": "post",
    "facebook.group_posts": "group",
    "facebook.transcript": "post",
    "instagram.comment_replies": "post",
    "instagram.comments": "post",
    "instagram.transcript": "post",
    "kick.live": "follower_count",
    "kick.transcript": "clip",
    "kwai.posts": "profile",
    "linkedin.transcript": "post",
    "reddit.comments": "post",
    "reddit.transcript": "post",
    "rumble.comments": "video",
    "rumble.transcript": "video",
    "snapchat.comments": "spotlight",
    "spotify.podcast_episodes": "podcast",
    "tiktok.comment_replies": "video",
    "tiktok.comments": "video",
    "tiktok.product_reviews": "product",
    "tiktok.transcript": "video",
    "twitch.transcript": "clip",
    "twitter.community_posts": "community",
    "twitter.transcript": "post",
    "youtube.comments": "video",
    "youtube.sponsors": "video",
    "youtube.transcript": "video",
}

_HandleExtractor = Callable[[str, tuple[str, ...]], tuple[str, str]]
_WireExtractor = Callable[
    [ScrapeCreatorsRouteDescriptor, SplitResult, tuple[str, ...]], tuple[str, str]
]
_ShapeValidator = Callable[[str, tuple[str, ...]], None]


def _segs(path: str) -> tuple[str, ...]:
    return tuple(seg for seg in path.split("/") if seg)


def _clean_handle(raw: str, route_id: str) -> str:
    handle = raw.strip().lstrip("@")
    if not handle:
        raise ValueError(f"cannot extract handle from URL for route {route_id!r}")
    return handle


def _extract_bluesky_handle(host: str, segs: tuple[str, ...]) -> tuple[str, str]:
    del host
    if len(segs) < 2 or segs[0].lower() != "profile":
        raise ValueError("Bluesky profile/posts URL must start with /profile/{handle}")
    if len(segs) >= 3 and segs[2].lower() == "post":
        raise ValueError("Bluesky post URL cannot be dispatched to a profile/posts route")
    return "handle", _clean_handle(segs[1], "bluesky")


def _extract_snapchat_handle(host: str, segs: tuple[str, ...]) -> tuple[str, str]:
    if host == "story.snapchat.com":
        if len(segs) >= 2 and segs[0].lower() == "s":
            return "handle", _clean_handle(segs[1], "snapchat.profile")
        raise ValueError("story.snapchat.com URL must match /s/{handle}")
    if not segs:
        raise ValueError("Snapchat profile URL is missing handle")
    head = segs[0].lower()
    if head in {"add", "u"} and len(segs) >= 2:
        return "handle", _clean_handle(segs[1], "snapchat.profile")
    if segs[0].startswith("@") and len(segs[0]) > 1:
        return "handle", _clean_handle(segs[0], "snapchat.profile")
    raise ValueError("Snapchat profile URL must match /add/{handle}, /u/{handle}, or /@{handle}")


def _extract_telegram_handle(host: str, segs: tuple[str, ...]) -> tuple[str, str]:
    del host
    if not segs:
        raise ValueError("Telegram channel URL is missing handle")
    if segs[0].lower() == "s":
        if len(segs) < 2 or (len(segs) >= 3 and segs[2].isdigit()):
            raise ValueError("Telegram channel/posts URL must match /s/{handle}")
        return "handle", _clean_handle(segs[1], "telegram")
    if len(segs) >= 2 and segs[1].isdigit():
        raise ValueError("Telegram post URL cannot be dispatched to a channel/posts route")
    return "handle", _clean_handle(segs[0], "telegram")


def _extract_youtube_channel_anchor(host: str, segs: tuple[str, ...]) -> tuple[str, str]:
    del host
    if not segs:
        raise ValueError("YouTube channel URL is missing handle or channel ID")
    head = segs[0].lower()
    if head == "channel" and len(segs) >= 2:
        return "channelId", segs[1]
    if segs[0].startswith("@") and len(segs[0]) > 1:
        return "handle", _clean_handle(segs[0], "youtube")
    if head in {"c", "user"} and len(segs) >= 2:
        return "handle", _clean_handle(segs[1], "youtube")
    raise ValueError(
        "YouTube channel feed URL must match /@{handle}, /channel/{id}, /c/{name}, or /user/{name}"
    )


def _extract_tiktok_handle(host: str, segs: tuple[str, ...]) -> tuple[str, str]:
    del host
    if not segs or not segs[0].startswith("@") or len(segs[0]) <= 1:
        raise ValueError("TikTok profile/feed URL must start with /@{handle}")
    if len(segs) >= 2 and segs[1].lower() in {"video", "photo", "collection", "live"}:
        raise ValueError("TikTok item/live URL cannot be dispatched to a profile/feed route")
    return "handle", _clean_handle(segs[0], "tiktok")


def _extract_threads_or_truth_handle(platform: str) -> _HandleExtractor:
    def _extract(host: str, segs: tuple[str, ...]) -> tuple[str, str]:
        del host
        if not segs or segs[0].lstrip("@").lower() in _THREADS_RESERVED:
            raise ValueError(f"{platform} profile/posts URL must start with /@{{handle}}")
        if len(segs) >= 2 and segs[1].lower() in {"post", "posts"}:
            raise ValueError(f"{platform} post URL cannot be dispatched to a profile/posts route")
        return "handle", _clean_handle(segs[0], platform)

    return _extract


def _extract_instagram_handle(host: str, segs: tuple[str, ...]) -> tuple[str, str]:
    del host
    if not segs or segs[0].lower() in _INSTAGRAM_RESERVED:
        raise ValueError("Instagram profile/feed URL must start with /{handle}/")
    if len(segs) >= 2 and segs[1].lower() in {"p", "reel", "tv"}:
        raise ValueError("Instagram post URL cannot be dispatched to a profile/feed route")
    return "handle", _clean_handle(segs[0], "instagram")


def _extract_twitter_handle(host: str, segs: tuple[str, ...]) -> tuple[str, str]:
    del host
    if not segs or segs[0].lower() in _TWITTER_RESERVED:
        raise ValueError("X/Twitter profile/posts URL must start with /{handle}")
    if len(segs) >= 2 and segs[1].lower() == "status":
        raise ValueError("X/Twitter status URL cannot be dispatched to a profile/posts route")
    return "handle", _clean_handle(segs[0], "twitter")


def _extract_twitch_handle(host: str, segs: tuple[str, ...]) -> tuple[str, str]:
    del host
    if not segs or segs[0].lower() in _TWITCH_RESERVED:
        raise ValueError("Twitch profile/feed URL must start with /{handle}")
    if len(segs) >= 2 and segs[1].lower() in {"clip", "clips"}:
        raise ValueError("Twitch clip URL cannot be dispatched to a channel route")
    return "handle", _clean_handle(segs[0], "twitch")


def _extract_pinterest_handle(host: str, segs: tuple[str, ...]) -> tuple[str, str]:
    del host
    if not segs or segs[0].lower() in _PINTEREST_RESERVED:
        raise ValueError("Pinterest user URL must start with /{handle}/")
    if len(segs) >= 2 and segs[1].lower() not in {"_created", "_saved"}:
        raise ValueError("Pinterest board URL cannot be dispatched to user pins/boards")
    return "handle", _clean_handle(segs[0], "pinterest")


def _extract_cosmos_handle(host: str, segs: tuple[str, ...]) -> tuple[str, str]:
    del host
    if not segs or segs[0].lower() == "e":
        raise ValueError("Cosmos profile/feed URL must start with /{handle}")
    if len(segs) >= 2 and segs[1].lower() not in {"elements", "clusters"}:
        raise ValueError("Cosmos cluster URL cannot be dispatched to a user feed route")
    return "handle", _clean_handle(segs[0], "cosmos")


def _extract_github_handle(host: str, segs: tuple[str, ...]) -> tuple[str, str]:
    del host
    if len(segs) != 1 or segs[0].lower() in _GITHUB_RESERVED:
        raise ValueError("GitHub user URL must match /{handle} (not a repository or /trending)")
    return "handle", _clean_handle(segs[0], "github")


_HANDLE_EXTRACTORS: Final[dict[str, _HandleExtractor]] = {
    "bluesky": _extract_bluesky_handle,
    "cosmos": _extract_cosmos_handle,
    "github": _extract_github_handle,
    "instagram": _extract_instagram_handle,
    "pinterest": _extract_pinterest_handle,
    "snapchat": _extract_snapchat_handle,
    "telegram": _extract_telegram_handle,
    "threads": _extract_threads_or_truth_handle("threads"),
    "tiktok": _extract_tiktok_handle,
    "truthsocial": _extract_threads_or_truth_handle("truthsocial"),
    "twitch": _extract_twitch_handle,
    "twitter": _extract_twitter_handle,
    "youtube": _extract_youtube_channel_anchor,
}


def _wire_handle(
    descriptor: ScrapeCreatorsRouteDescriptor, parsed: SplitResult, segs: tuple[str, ...]
) -> tuple[str, str]:
    if descriptor.route_id == "tiktok.user_live":
        if len(segs) < 2 or not segs[0].startswith("@") or segs[1].lower() != "live":
            raise ValueError("TikTok user_live URL must match /@{handle}/live")
        return "handle", _clean_handle(segs[0], descriptor.route_id)
    extractor = _HANDLE_EXTRACTORS.get(descriptor.platform)
    if extractor is None:
        raise ValueError(f"unsupported handle extractor for {descriptor.route_id!r}")
    return extractor((parsed.hostname or "").lower(), segs)


def _wire_subreddit(
    descriptor: ScrapeCreatorsRouteDescriptor, parsed: SplitResult, segs: tuple[str, ...]
) -> tuple[str, str]:
    del descriptor, parsed
    if len(segs) < 2 or segs[0].lower() != "r":
        raise ValueError("Reddit subreddit URL must match /r/{subreddit}")
    if len(segs) >= 3 and segs[2].lower() == "comments":
        raise ValueError("Reddit post URL cannot be dispatched to subreddit route")
    return "subreddit", segs[1]


def _wire_playlist_id(
    descriptor: ScrapeCreatorsRouteDescriptor, parsed: SplitResult, segs: tuple[str, ...]
) -> tuple[str, str]:
    del descriptor, segs
    playlist_ids = parse_qs(parsed.query).get("list", [])
    if not playlist_ids or not playlist_ids[0].strip():
        raise ValueError("YouTube playlist URL requires a non-empty 'list' query parameter")
    return "playlist_id", playlist_ids[0].strip()


def _wire_audio_id(
    descriptor: ScrapeCreatorsRouteDescriptor, parsed: SplitResult, segs: tuple[str, ...]
) -> tuple[str, str]:
    del descriptor, parsed
    if len(segs) < 3 or segs[0].lower() != "reels" or segs[1].lower() != "audio":
        raise ValueError("Instagram audio_reels URL must match /reels/audio/{audio_id}/")
    return "audio_id", segs[2]


def _wire_highlight_id(
    descriptor: ScrapeCreatorsRouteDescriptor, parsed: SplitResult, segs: tuple[str, ...]
) -> tuple[str, str]:
    del descriptor, parsed
    if len(segs) < 3 or segs[0].lower() != "stories" or segs[1].lower() != "highlights":
        raise ValueError("Instagram highlight_detail URL must match /stories/highlights/{id}/")
    return "id", segs[2]


def _wire_clip_id(
    descriptor: ScrapeCreatorsRouteDescriptor, parsed: SplitResult, segs: tuple[str, ...]
) -> tuple[str, str]:
    del descriptor, parsed
    if len(segs) < 2 or segs[0].lower() != "music":
        raise ValueError("TikTok song URL must match /music/{slug}-{clipId}")
    match = _CLIP_ID_SUFFIX_RE.search(segs[1])
    if match is None or not isinstance(clip_id := match.group(1), str):
        raise ValueError("TikTok song URL is missing a numeric clipId suffix")
    return "clipId", clip_id


def _wire_ad_id(
    descriptor: ScrapeCreatorsRouteDescriptor, parsed: SplitResult, segs: tuple[str, ...]
) -> tuple[str, str]:
    del descriptor
    ad_ids = parse_qs(parsed.query).get("ad_id", [])
    if ad_ids and ad_ids[0].strip():
        return "ad_id", ad_ids[0].strip()
    if len(segs) >= 2 and segs[-1].lower() != "detail":
        return "ad_id", segs[-1]
    raise ValueError("TikTok ad URL requires 'ad_id' query parameter or detail ID segment")


_NON_URL_WIRE_EXTRACTORS: Final[dict[str, _WireExtractor]] = {
    "ad_id": _wire_ad_id,
    "audio_id": _wire_audio_id,
    "clipId": _wire_clip_id,
    "handle": _wire_handle,
    "id": _wire_highlight_id,
    "playlist_id": _wire_playlist_id,
    "subreddit": _wire_subreddit,
}


def _validate_linkedin_company_posts(rid: str, segs: tuple[str, ...]) -> None:
    if len(segs) < 2 or segs[0].lower() not in {"company", "school"}:
        raise ValueError(f"{rid} requires a /company/{{slug}} URL")


def _validate_reddit_subreddit_details(rid: str, segs: tuple[str, ...]) -> None:
    if (
        len(segs) < 2
        or segs[0].lower() != "r"
        or (len(segs) >= 3 and segs[2].lower() == "comments")
    ):
        raise ValueError(f"{rid} requires an /r/{{subreddit}} URL")


def _validate_facebook_profile_tab(rid: str, segs: tuple[str, ...]) -> None:
    if not segs or segs[0].lower() in _FACEBOOK_NON_PROFILE_HEADS:
        raise ValueError(f"{rid} requires a Facebook page/profile URL")
    if len(segs) >= 3 or (len(segs) == 2 and segs[1].lower() not in _FACEBOOK_PROFILE_TABS):
        raise ValueError(f"{rid} requires a Facebook page/profile URL")


def _validate_flickr_posts(rid: str, segs: tuple[str, ...]) -> None:
    if len(segs) != 2 or segs[0].lower() not in {"people", "photos"}:
        raise ValueError(f"{rid} requires /people/{{handle}} or /photos/{{handle}}")


def _validate_github_user_tab(rid: str, segs: tuple[str, ...]) -> None:
    del rid
    _extract_github_handle("github.com", segs)


def _validate_soundcloud_tracks(rid: str, segs: tuple[str, ...]) -> None:
    if not segs or (len(segs) >= 2 and segs[1].lower() != "tracks"):
        raise ValueError(f"{rid} requires /{{handle}} or /{{handle}}/tracks")


_NON_DEFAULT_URL_VALIDATORS: Final[dict[str, _ShapeValidator]] = {
    "facebook.photos": _validate_facebook_profile_tab,
    "facebook.posts": _validate_facebook_profile_tab,
    "facebook.profile_events": _validate_facebook_profile_tab,
    "facebook.reels": _validate_facebook_profile_tab,
    "facebook.videos": _validate_facebook_profile_tab,
    "flickr.posts": _validate_flickr_posts,
    "github.activity": _validate_github_user_tab,
    "github.contributions": _validate_github_user_tab,
    "github.followers": _validate_github_user_tab,
    "github.following": _validate_github_user_tab,
    "github.repositories": _validate_github_user_tab,
    "linkedin.company_posts": _validate_linkedin_company_posts,
    "reddit.subreddit_details": _validate_reddit_subreddit_details,
    "soundcloud.artist_tracks": _validate_soundcloud_tracks,
}


def _validate_non_default_url_shape(descriptor: ScrapeCreatorsRouteDescriptor, url: str) -> None:
    rid = descriptor.route_id
    expected_parent = _PARENT_DEFAULT_RESOURCE.get(rid)
    if expected_parent is not None:
        if infer_default_fetch_resource(descriptor.platform, url) != expected_parent:
            raise ValueError(
                f"URL path does not match {expected_parent!r} target required by route {rid!r}"
            )
        return
    validator = _NON_DEFAULT_URL_VALIDATORS.get(rid)
    if validator is not None:
        validator(rid, _segs(urlsplit(url).path or ""))


def _validate_request_flags(request: FetchRequest) -> None:
    if request.zero_data_retention:
        raise ValueError("ScrapeCreators does not support zero_data_retention")
    if request.url_count > 1:
        raise ValueError("ScrapeCreators Fetch supports only a single URL per request")
    if request.pdf_pages > 0:
        raise ValueError("ScrapeCreators Fetch does not support pdf_pages")
    if request.json_extract:
        raise ValueError("ScrapeCreators Fetch does not support json_extract")
    if request.enhanced:
        raise ValueError("ScrapeCreators Fetch does not support enhanced extraction")


def _option_map(options: ScrapeCreatorsFetchOptions | None) -> dict[str, object]:
    if options is None:
        return {}
    return {
        name: getattr(options, name)
        for name in ScrapeCreatorsFetchOptions.model_fields
        if name not in {"platform", "resource"} and getattr(options, name) is not None
    }


def _collect_anchor_entries(
    descriptor: ScrapeCreatorsRouteDescriptor,
    canonical_url: str,
    values: Mapping[str, object],
) -> list[tuple[str, str, object]]:
    wire = descriptor.matcher.url_wire_param
    if wire is None:
        return []
    explicit_allowed = _EXPLICIT_ANCHOR_OPTS & descriptor.allowed_options
    if any(opt in values for opt in explicit_allowed):
        return []
    if wire == "url":
        if not descriptor.matcher.default_for_url:
            _validate_non_default_url_shape(descriptor, canonical_url)
        return [("url", "url", canonical_url)]
    extractor = _NON_URL_WIRE_EXTRACTORS.get(wire)
    if extractor is None:
        raise ValueError(f"unsupported url_wire_param {wire!r} on route {descriptor.route_id!r}")
    parsed = urlsplit(canonical_url)
    wire_name, extracted = extractor(descriptor, parsed, _segs(parsed.path or ""))
    return [(wire_name, wire_name, extracted)]


def build_scrapecreators_fetch_request(
    request: FetchRequest,
    *,
    raw_url: str | None = None,
) -> ScrapeCreatorsWireRequest:
    """Resolve one ``FetchRequest`` into a single deterministic fixed-host wire request."""
    _validate_request_flags(request)
    target_url = raw_url if raw_url is not None else str(request.url)
    validate_raw_fetch_url(target_url)
    options = request.provider_options.scrapecreators if request.provider_options else None
    descriptor = resolve_fetch_route(target_url, options)
    if descriptor.primitive != "fetch" or descriptor.exposure != "enabled":
        raise ValueError(f"route {descriptor.route_id!r} is not an enabled Fetch route")

    canonical_url = canonicalize_public_url(target_url)
    if descriptor.route_id == "reddit.post":
        p = urlsplit(canonical_url)
        if p.path not in ("", "/") and p.path.endswith("/"):
            canonical_url = urlunsplit(p._replace(path=p.path.rstrip("/") or "/"))
    values = _option_map(options)
    override = _CACHE_MAX_AGE_OVERRIDE.get()
    if override is not _UNSET:
        if override is None:
            values.pop("cache_max_age", None)
        elif (
            isinstance(override, str)
            and descriptor.freshness.supports_cache_max_age
            and not values.get("download_media")
        ):
            values["cache_max_age"] = override
    wire_entries = _collect_anchor_entries(descriptor, canonical_url, values)

    for opt_name, raw_val in values.items():
        wire_name = descriptor.wire_param_for(opt_name)
        if wire_name is None:
            raise ValueError(f"option {opt_name!r} has no wire mapping on {descriptor.route_id!r}")
        if opt_name == "handle" and isinstance(raw_val, str):
            raw_val = _clean_handle(raw_val, descriptor.route_id)
        wire_entries.append((opt_name, wire_name, raw_val))

    return build_wire_request(
        descriptor,
        tuple(wire_entries),
        canonical_target_url=canonical_url,
        option_values=values,
    )
