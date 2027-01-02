"""Pure URL host, separator, and path matchers for ScrapeCreators Fetch routes.

Kept strictly inside ``polyweb.models`` (stdlib only) so raw URL inspection runs
before ``AnyHttpUrl`` normalization and every platform matcher stays small and
deterministic.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Final
from urllib.parse import parse_qs, urlsplit

from polyweb.models.scrapecreators.descriptor import ScrapeCreatorsRouteDescriptor
from polyweb.models.scrapecreators.inventory import FETCH_HOST_TO_PLATFORM

_LINK_IN_BIO_PLATFORMS: Final[frozenset[str]] = frozenset(
    {"linktree", "komi", "pillar", "linkbio", "linkme"}
)
_TWITCH_RESERVED: Final[frozenset[str]] = frozenset(
    {"videos", "directory", "downloads", "jobs", "p", "settings", "search", "u", "clip", "clips"}
)
_EXPLICIT_ANCHOR_OPTS: Final[frozenset[str]] = frozenset(
    {
        "handle",
        "subreddit",
        "user_id",
        "channel_id",
        "feedback_id",
        "page_id",
        "group_id",
        "product_id",
        "item_id",
    }
)
_ENCODED_SEPARATORS: Final[tuple[str, ...]] = ("%2f", "%5c", "%252f", "%255c", "%2e")

_PlatformInfer = Callable[[str, tuple[str, ...], str], str | None]


def _extract_raw_authority_and_path(raw: str) -> tuple[str, str]:
    sep = raw.find("://")
    rest = raw[sep + 3 :] if sep >= 0 else raw
    slash = rest.find("/")
    qmark = rest.find("?")
    hmark = rest.find("#")
    ends = [idx for idx in (slash, qmark, hmark) if idx >= 0]
    auth_end = min(ends) if ends else len(rest)
    authority = rest[:auth_end]
    path_tail = rest[slash:] if slash >= 0 and slash <= auth_end else ""
    path_ends = [idx for idx in (path_tail.find("?"), path_tail.find("#")) if idx >= 0]
    path = path_tail[: min(path_ends)] if path_ends else path_tail
    return authority, path


def validate_raw_fetch_url(raw_url: str) -> None:
    """Reject raw backslashes, bare authority ``@``, dot-segments, and encoded separators."""
    stripped = raw_url.strip()
    if "\\" in stripped:
        raise ValueError("ScrapeCreators Fetch URLs must not contain backslashes")
    authority, raw_path = _extract_raw_authority_and_path(stripped)
    if "@" in authority:
        raise ValueError("ScrapeCreators Fetch URLs must not contain credentials or '@' authority")
    lower_path = raw_path.lower()
    if any(token in lower_path for token in _ENCODED_SEPARATORS):
        raise ValueError("ScrapeCreators Fetch URLs must not contain encoded separators or dots")
    segments = [seg for seg in raw_path.split("/") if seg]
    if any(seg in {".", ".."} for seg in segments):
        raise ValueError("ScrapeCreators Fetch URLs must not contain dot path segments")


def resolve_fetch_platform_for_url(url: str) -> str:
    """Validate a public HTTPS URL and resolve its canonical ScrapeCreators Fetch platform."""
    validate_raw_fetch_url(url)
    parsed = urlsplit(url.strip())
    if parsed.scheme.lower() != "https":
        raise ValueError("ScrapeCreators Fetch requires an HTTPS URL")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("ScrapeCreators Fetch URLs must not contain credentials")
    if parsed.port is not None and parsed.port != 443:
        raise ValueError("ScrapeCreators Fetch URLs must not use non-standard ports")
    host = (parsed.hostname or "").lower()
    platform = FETCH_HOST_TO_PLATFORM.get(host)
    if platform is None:
        raise ValueError(f"host {host!r} is not a documented ScrapeCreators Fetch host")
    return platform


def _segs(path: str) -> tuple[str, ...]:
    return tuple(seg for seg in path.split("/") if seg)


def _infer_tiktok_ad(segs: tuple[str, ...], query: str) -> str | None:
    if "ad_id" in parse_qs(query):
        return "ad"
    return "ad" if len(segs) >= 2 else None


def _infer_tiktok_shop(segs: tuple[str, ...]) -> str | None:
    if not segs:
        return None
    if "pdp" in segs or "product" in segs:
        return "product"
    return "shop_products"


def _infer_tiktok_user(segs: tuple[str, ...]) -> str | None:
    if len(segs) == 1:
        return "profile"
    sub = segs[1].lower()
    if sub in {"video", "photo"} and len(segs) >= 3:
        return "video"
    if sub == "live":
        return "user_live"
    return "collection_videos" if sub == "collection" and len(segs) >= 3 else None


def _infer_tiktok_host_shortcut(host: str, segs: tuple[str, ...], query: str) -> str | None:
    if host in {"library.tiktok.com", "ads.tiktok.com"}:
        return _infer_tiktok_ad(segs, query)
    if host == "shop.tiktok.com":
        return _infer_tiktok_shop(segs)
    if host in {"vm.tiktok.com", "vt.tiktok.com"}:
        return "video" if segs else None
    return None


def _infer_tiktok(host: str, segs: tuple[str, ...], query: str) -> str | None:
    if host not in {"tiktok.com", "www.tiktok.com", "m.tiktok.com"}:
        return _infer_tiktok_host_shortcut(host, segs, query)
    if not segs:
        return None
    head = segs[0].lower()
    if head == "shop":
        return _infer_tiktok_shop(segs)
    if head in {"explore", "discover"}:
        return "trending"
    if head == "music":
        return "song" if len(segs) >= 2 else None
    return _infer_tiktok_user(segs) if segs[0].startswith("@") else None


def _infer_instagram_section(head: str, segs: tuple[str, ...]) -> str | None:
    if head in {"p", "reel", "tv"}:
        return "post" if len(segs) >= 2 else None
    if head == "reels":
        is_audio = len(segs) >= 3 and segs[1].lower() == "audio"
        return "audio_reels" if is_audio else ("trending" if len(segs) == 1 else "post")
    if head == "stories":
        is_hl = len(segs) >= 3 and segs[1].lower() == "highlights"
        return "highlight_detail" if is_hl else None
    return None


def _infer_instagram(host: str, segs: tuple[str, ...], query: str) -> str | None:
    del host, query
    if not segs:
        return None
    section = _infer_instagram_section(segs[0].lower(), segs)
    if section is not None:
        return section
    if len(segs) >= 3 and segs[1].lower() in {"p", "reel"}:
        return "post"
    return "profile" if len(segs) == 1 else None


def _infer_youtube_query_or_short(head: str, segs: tuple[str, ...], query: str) -> str | None:
    if head == "watch":
        return "video" if "v" in parse_qs(query) else None
    if head == "playlist":
        return "playlist" if "list" in parse_qs(query) else None
    if head == "shorts":
        return "trending" if len(segs) == 1 else "video"
    if head in {"live", "post"} and len(segs) >= 2:
        return "video" if head == "live" else "community_post"
    return None


def _infer_youtube(host: str, segs: tuple[str, ...], query: str) -> str | None:
    if host == "youtu.be":
        return "video" if segs else None
    if not segs:
        return None
    head = segs[0].lower()
    direct = _infer_youtube_query_or_short(head, segs, query)
    if direct is not None:
        return direct
    if head.startswith("@"):
        return "channel"
    return "channel" if head in {"channel", "c", "user"} and len(segs) >= 2 else None


def _infer_facebook_ads_or_market(head: str, segs: tuple[str, ...], query: str) -> str | None:
    if head == "ads":
        ok = len(segs) >= 2 and segs[1].lower() == "library" and "id" in parse_qs(query)
        return "ad" if ok else None
    if head == "marketplace":
        ok = len(segs) >= 3 and segs[1].lower() == "item"
        return "marketplace_item" if ok else None
    return None


def _infer_facebook_section(head: str, segs: tuple[str, ...], query: str) -> str | None:
    first = _infer_facebook_ads_or_market(head, segs, query)
    if first is not None:
        return first
    if head == "events" and len(segs) >= 2:
        return "events" if segs[1].lower() == "explore" else "event_details"
    if head in {"groups", "answers"} and len(segs) >= 2:
        return "group" if head == "groups" else "answers"
    return None


def _infer_facebook(host: str, segs: tuple[str, ...], query: str) -> str | None:
    if host == "fb.watch":
        return "post" if segs else None
    if not segs:
        return None
    head = segs[0].lower()
    section = _infer_facebook_section(head, segs, query)
    if section is not None:
        return section
    if head in {"reel", "watch", "share", "permalink.php", "story.php"}:
        return "post"
    if len(segs) >= 2 and segs[1].lower() in {"posts", "videos", "reel", "photos"}:
        return "post"
    return "profile" if len(segs) == 1 else None


_PREFIX_MAP_PLATFORMS: Final[dict[str, dict[str, str]]] = {
    "linkedin": {
        "in": "profile",
        "company": "company",
        "school": "company",
        "posts": "post",
        "feed": "post",
        "jobs": "job",
        "ad-library": "ad",
    },
    "spotify": {
        "user": "profile",
        "artist": "artist",
        "track": "track",
        "album": "album",
        "playlist": "playlist",
        "show": "podcast",
    },
}


def _infer_github(host: str, segs: tuple[str, ...], query: str) -> str | None:
    del host, query
    if not segs:
        return None
    if segs[0].lower() == "trending":
        is_devs = len(segs) >= 2 and segs[1].lower() == "developers"
        return "trending_developers" if is_devs else "trending_repositories"
    return "profile" if len(segs) == 1 else "repository"


def _infer_twitter(host: str, segs: tuple[str, ...], query: str) -> str | None:
    del host, query
    if not segs:
        return None
    if segs[0].lower() == "i":
        return "community" if len(segs) >= 3 and segs[1].lower() == "communities" else None
    if len(segs) >= 3 and segs[1].lower() == "status":
        return "post"
    return "profile" if len(segs) == 1 else None


def _infer_reddit(host: str, segs: tuple[str, ...], query: str) -> str | None:
    del query
    if host in {"redd.it", "v.redd.it"}:
        return "post" if segs else None
    if len(segs) < 2:
        return None
    head = segs[0].lower()
    if head in {"user", "u"}:
        return "profile"
    if head == "r":
        is_post = len(segs) >= 4 and segs[2].lower() == "comments"
        return "post" if is_post else "subreddit"
    return None


def _infer_pinterest(host: str, segs: tuple[str, ...], query: str) -> str | None:
    del query
    if host == "pin.it":
        return "pin" if segs else None
    if not segs:
        return None
    head = segs[0].lower()
    if head == "pin":
        return "pin" if len(segs) >= 2 else None
    if head == "ideas":
        return "topic" if len(segs) >= 2 else None
    return "profile" if len(segs) == 1 else "board"


def _infer_amazon(host: str, segs: tuple[str, ...], query: str) -> str | None:
    del host, query
    return "shop" if len(segs) >= 2 and segs[0].lower() == "shop" else None


def _infer_google_ad(host: str, segs: tuple[str, ...], query: str) -> str | None:
    del host, query
    valid = len(segs) >= 4 and segs[0].lower() == "advertiser" and segs[2].lower() == "creative"
    return "ad" if valid else None


def _infer_apple_music(host: str, segs: tuple[str, ...], query: str) -> str | None:
    del host, query
    if len(segs) < 3:
        return None
    return {"artist": "artist", "album": "album", "song": "track"}.get(segs[1].lower())


def _infer_soundcloud(host: str, segs: tuple[str, ...], query: str) -> str | None:
    del host, query
    if not segs:
        return None
    return "artist" if len(segs) == 1 else "track"


def _infer_twitch(host: str, segs: tuple[str, ...], query: str) -> str | None:
    del query
    if not segs:
        return None
    if host == "clips.twitch.tv":
        return "clip"
    if len(segs) >= 3 and segs[1].lower() == "clip":
        return "clip"
    if segs[0].lower() in _TWITCH_RESERVED:
        return None
    return "profile" if len(segs) == 1 else None


def _infer_kick(host: str, segs: tuple[str, ...], query: str) -> str | None:
    del host, query
    if not segs:
        return None
    if len(segs) >= 3 and segs[1].lower() == "videos":
        return "video"
    if len(segs) >= 3 and segs[1].lower() == "clips":
        return "clip"
    return "follower_count" if len(segs) == 1 else None


def _infer_threads_truth(host: str, segs: tuple[str, ...], query: str) -> str | None:
    del host, query
    if not segs:
        return None
    if len(segs) >= 3 and segs[1].lower() in {"post", "posts"}:
        return "post"
    return "profile" if len(segs) == 1 else None


def _infer_bluesky(host: str, segs: tuple[str, ...], query: str) -> str | None:
    del host, query
    if len(segs) < 2 or segs[0].lower() != "profile":
        return None
    return "post" if len(segs) >= 4 and segs[2].lower() == "post" else "profile"


def _infer_telegram(host: str, segs: tuple[str, ...], query: str) -> str | None:
    del host, query
    if not segs:
        return None
    if segs[0].lower() == "s":
        if len(segs) >= 3 and segs[2].isdigit():
            return "post"
        return "channel" if len(segs) >= 2 else None
    if len(segs) >= 2 and segs[1].isdigit():
        return "post"
    return "channel"


def _infer_snapchat_main(segs: tuple[str, ...]) -> str | None:
    head = segs[0].lower()
    if head == "spotlight":
        return "spotlight" if len(segs) >= 2 else None
    if head.startswith("@") and len(head) > 1:
        return "profile"
    return "profile" if head in {"add", "u"} and len(segs) >= 2 else None


def _infer_snapchat(host: str, segs: tuple[str, ...], query: str) -> str | None:
    del query
    if not segs:
        return None
    if host == "t.snapchat.com":
        return "spotlight"
    if host == "story.snapchat.com":
        return "profile" if segs[0].lower() == "s" and len(segs) >= 2 else None
    return _infer_snapchat_main(segs)


def _infer_cosmos(host: str, segs: tuple[str, ...], query: str) -> str | None:
    del host, query
    if not segs:
        return None
    if segs[0].lower() == "e":
        return "post" if len(segs) >= 2 else None
    return "profile" if len(segs) == 1 else "cluster"


def _infer_flickr(host: str, segs: tuple[str, ...], query: str) -> str | None:
    del query
    if not segs:
        return None
    if host == "flic.kr":
        return "post" if segs[0].lower() == "p" and len(segs) >= 2 else None
    head = segs[0].lower()
    if head == "people":
        return "profile" if len(segs) >= 2 else None
    if head == "photos" and len(segs) >= 2:
        return "post" if len(segs) >= 3 else "profile"
    return None


def _infer_kwai(host: str, segs: tuple[str, ...], query: str) -> str | None:
    del host, query
    if not segs:
        return None
    if len(segs) >= 3 and segs[1].lower() == "video":
        return "post"
    return "profile"


def _infer_rumble(host: str, segs: tuple[str, ...], query: str) -> str | None:
    del host, query
    if not segs:
        return None
    return "videos" if segs[0].lower() in {"c", "user"} else "video"


_PLATFORM_INFERRERS: Final[dict[str, _PlatformInfer]] = {
    "tiktok": _infer_tiktok,
    "instagram": _infer_instagram,
    "youtube": _infer_youtube,
    "facebook": _infer_facebook,
    "github": _infer_github,
    "twitter": _infer_twitter,
    "reddit": _infer_reddit,
    "pinterest": _infer_pinterest,
    "amazon": _infer_amazon,
    "google": _infer_google_ad,
    "apple_music": _infer_apple_music,
    "soundcloud": _infer_soundcloud,
    "twitch": _infer_twitch,
    "kick": _infer_kick,
    "threads": _infer_threads_truth,
    "truthsocial": _infer_threads_truth,
    "bluesky": _infer_bluesky,
    "telegram": _infer_telegram,
    "snapchat": _infer_snapchat,
    "cosmos": _infer_cosmos,
    "flickr": _infer_flickr,
    "kwai": _infer_kwai,
    "rumble": _infer_rumble,
}


def infer_default_fetch_resource(platform: str, url: str) -> str | None:
    """Infer the default ScrapeCreators Fetch resource from a documented public URL."""
    parsed = urlsplit(url.strip())
    host = (parsed.hostname or "").lower()
    segs = _segs(parsed.path or "")
    if platform in _LINK_IN_BIO_PLATFORMS:
        return "link_in_bio" if segs else None
    if platform in _PREFIX_MAP_PLATFORMS:
        return _PREFIX_MAP_PLATFORMS[platform].get(segs[0].lower()) if len(segs) >= 2 else None
    inferrer = _PLATFORM_INFERRERS.get(platform)
    return inferrer(host, segs, parsed.query) if inferrer is not None else None


def _has_explicit_anchor(
    descriptor: ScrapeCreatorsRouteDescriptor,
    values: Mapping[str, object] | None,
) -> bool:
    if not values:
        return False
    allowed = descriptor.allowed_options
    return any(opt in allowed and values.get(opt) is not None for opt in _EXPLICIT_ANCHOR_OPTS)


def validate_url_for_fetch_descriptor(
    descriptor: ScrapeCreatorsRouteDescriptor,
    url: str,
    values: Mapping[str, object] | None = None,
) -> None:
    """Verify host allowlist and non-empty resource anchor path for a resolved Fetch route."""
    parsed = urlsplit(url.strip())
    host = (parsed.hostname or "").lower()
    if host not in descriptor.matcher.hosts:
        raise ValueError(f"host {host!r} is not supported by route {descriptor.route_id!r}")
    if descriptor.matcher.url_wire_param is None or _has_explicit_anchor(descriptor, values):
        return
    segs = _segs(parsed.path or "")
    if not segs:
        raise ValueError(
            f"URL path is missing required target anchor for route {descriptor.route_id!r}"
        )
    if descriptor.matcher.default_for_url:
        inferred = infer_default_fetch_resource(descriptor.platform, url)
        if inferred != descriptor.resource:
            raise ValueError(
                f"URL path does not match canonical target for route {descriptor.route_id!r}"
            )
