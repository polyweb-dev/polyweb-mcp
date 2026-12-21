"""Pure ScrapeCreators route and option resolution helpers.

Shared by strict Pydantic option validators, FetchRequest validation, and
future adapter/service layers. Performs no I/O, no hidden lookups, and no
vendor SDK imports.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final
from urllib.parse import parse_qs, urlsplit

from polyweb.models.scrapecreators.descriptor import (
    TIKTOK_AD_LIBRARY_EU_REGIONS,
    CursorSpec,
    ScrapeCreatorsRouteDescriptor,
)
from polyweb.models.scrapecreators.inventory import (
    DEFAULT_SEARCH_RESOURCE_BY_PLATFORM,
    FETCH_HOST_TO_PLATFORM,
    FETCH_ROUTES,
    FETCH_ROUTES_BY_PLATFORM,
    SEARCH_ROUTES,
)

_LINK_IN_BIO_PLATFORMS: Final[frozenset[str]] = frozenset(
    {"linktree", "komi", "pillar", "linkbio", "linkme"}
)
_SINGLE_RESOURCE_PLATFORMS: Final[dict[str, str]] = {
    "amazon": "shop",
    "google": "ad",
}


def _parse_int_cursor(raw: str, spec: CursorSpec) -> None:
    if not raw or not (raw.isascii() and raw.isdigit()):
        raise ValueError(f"cursor must be an integer for wire parameter {spec.wire_param!r}")
    value = int(raw)
    if spec.min_value is not None and value < spec.min_value:
        raise ValueError(f"cursor must be >= {spec.min_value}")
    if spec.max_value is not None and value > spec.max_value:
        raise ValueError(f"cursor must be <= {spec.max_value}")


def _validate_cursor_and_page(
    descriptor: ScrapeCreatorsRouteDescriptor,
    values: Mapping[str, object],
    *,
    check_required: bool = True,
) -> None:
    cursor_val = values.get("cursor")
    page_val = values.get("page")
    if cursor_val is not None and page_val is not None:
        raise ValueError("cursor and page cannot both be provided")
    spec = descriptor.cursor
    if spec is None:
        return
    if check_required and spec.required and cursor_val is None:
        raise ValueError(
            f"route {descriptor.route_id!r} requires an explicit 'cursor' "
            f"(wire parameter {spec.wire_param!r})"
        )
    if isinstance(cursor_val, str) and spec.wire_type == "integer":
        _parse_int_cursor(cursor_val, spec)
    if isinstance(page_val, int) and not isinstance(page_val, bool):
        if spec.min_value is not None and page_val < spec.min_value:
            raise ValueError(f"page must be >= {spec.min_value}")
        if spec.max_value is not None and page_val > spec.max_value:
            raise ValueError(f"page must be <= {spec.max_value}")


def _validate_tiktok_ad_region(region: object) -> None:
    if not isinstance(region, str) or region.lower() == "all":
        return
    codes = [part.strip().upper() for part in region.split(",")]
    if not codes or any(code not in TIKTOK_AD_LIBRARY_EU_REGIONS for code in codes):
        raise ValueError(
            "TikTok Ad Library 'region' must be 'all' or comma-separated supported EU/EEA/UK codes"
        )


def _validate_ranges(values: Mapping[str, object]) -> None:
    min_price = values.get("min_price")
    max_price = values.get("max_price")
    if (
        isinstance(min_price, (int, float))
        and isinstance(max_price, (int, float))
        and min_price > max_price
    ):
        raise ValueError("min_price must not exceed max_price")
    start_time = values.get("start_time")
    end_time = values.get("end_time")
    if isinstance(start_time, int) and isinstance(end_time, int) and start_time > end_time:
        raise ValueError("start_time must not exceed end_time")


def _validate_anchors_and_companions(
    descriptor: ScrapeCreatorsRouteDescriptor,
    provided: set[str],
    values: Mapping[str, object],
    *,
    check_required: bool = True,
) -> None:
    if check_required:
        missing = [name for name in descriptor.required_options if name not in provided]
        if missing:
            raise ValueError(
                f"route {descriptor.route_id!r} requires option(s): {', '.join(missing)}"
            )
        for group in descriptor.any_of_options:
            if not any(name in provided for name in group):
                raise ValueError(
                    f"route {descriptor.route_id!r} requires at least one of: {', '.join(group)}"
                )
    for opt_name, companion in descriptor.companion_options:
        if opt_name in provided and values.get(opt_name) is not False and companion not in provided:
            raise ValueError(
                f"option {opt_name!r} on route {descriptor.route_id!r} requires {companion!r}"
            )


def validate_options_for_descriptor(
    descriptor: ScrapeCreatorsRouteDescriptor,
    values: Mapping[str, object],
    *,
    check_required: bool = True,
) -> None:
    """Validate caller option values against one exact route descriptor."""
    if values.get("allow_long_transcription") is True:
        raise ValueError(
            "allow_long_transcription=true is disabled because paid AI transcription "
            "has no enforceable upstream duration cap"
        )
    provided = {k for k, v in values.items() if v is not None}
    unsupported = sorted(provided - descriptor.allowed_options)
    if unsupported:
        raise ValueError(
            f"option(s) {', '.join(unsupported)} are not supported by route {descriptor.route_id!r}"
        )
    for opt_name in sorted(provided):
        allowed = descriptor.allowed_values(opt_name)
        val = values[opt_name]
        if allowed is not None and val not in allowed:
            raise ValueError(
                f"invalid value {val!r} for {opt_name!r} on {descriptor.route_id!r}; "
                f"allowed: {', '.join(allowed)}"
            )
    _validate_anchors_and_companions(descriptor, provided, values, check_required=check_required)
    _validate_cursor_and_page(descriptor, values, check_required=check_required)
    _validate_ranges(values)
    if descriptor.route_id == "tiktok.ad_library.search" and "region" in provided:
        _validate_tiktok_ad_region(values["region"])


def resolve_search_descriptor(
    platform: str = "google",
    resource: str | None = None,
    values: Mapping[str, object] | None = None,
) -> ScrapeCreatorsRouteDescriptor:
    """Resolve and validate one Search route descriptor from platform, resource, and options."""
    resolved_resource = resource or DEFAULT_SEARCH_RESOURCE_BY_PLATFORM.get(platform)
    if resolved_resource is None:
        valid = sorted(res for plat, res in SEARCH_ROUTES if plat == platform)
        if not valid:
            raise ValueError(f"unsupported ScrapeCreators search platform {platform!r}")
        raise ValueError(
            f"platform {platform!r} requires an explicit search resource; choose one of: "
            f"{', '.join(valid)}"
        )
    descriptor = SEARCH_ROUTES.get((platform, resolved_resource))
    if descriptor is None:
        valid = sorted(res for plat, res in SEARCH_ROUTES if plat == platform)
        raise ValueError(
            f"resource {resolved_resource!r} is not supported for ScrapeCreators search "
            f"platform {platform!r}; allowed: {', '.join(valid)}"
        )
    if values is not None:
        validate_options_for_descriptor(descriptor, values)
    return descriptor


def resolve_fetch_platform_for_url(url: str) -> str:
    """Validate a public HTTPS URL and resolve its canonical ScrapeCreators Fetch platform."""
    parsed = urlsplit(url.strip())
    if parsed.scheme.lower() != "https":
        raise ValueError("ScrapeCreators Fetch requires an HTTPS URL")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("ScrapeCreators Fetch URLs must not contain credentials")
    if parsed.port is not None and parsed.port != 443:
        raise ValueError("ScrapeCreators Fetch URLs must not use non-standard ports")
    raw_path = parsed.path or ""
    if "\\" in raw_path or "%2f" in raw_path.lower() or "%5c" in raw_path.lower():
        raise ValueError(
            "ScrapeCreators Fetch URLs must not contain encoded or backslash separators"
        )
    host = (parsed.hostname or "").lower()
    platform = FETCH_HOST_TO_PLATFORM.get(host)
    if platform is None:
        raise ValueError(f"host {host!r} is not a documented ScrapeCreators Fetch host")
    return platform


def _segs(path: str) -> tuple[str, ...]:
    return tuple(seg for seg in path.split("/") if seg)


def _infer_tiktok(host: str, segs: tuple[str, ...]) -> str | None:
    if host in {"library.tiktok.com", "ads.tiktok.com"}:
        return "ad"
    if host == "shop.tiktok.com" or (segs and segs[0] == "shop"):
        if "pdp" in segs or "product" in segs:
            return "product"
        return "shop_products" if segs else None
    if host in {"vm.tiktok.com", "vt.tiktok.com"}:
        return "video" if segs else None
    if not segs:
        return None
    head = segs[0].lower()
    if head in {"explore", "discover"}:
        return "trending"
    if head == "music" and len(segs) >= 2:
        return "song"
    if segs[0].startswith("@"):
        return _infer_tiktok_user_path(segs)
    return None


def _infer_tiktok_user_path(segs: tuple[str, ...]) -> str | None:
    if len(segs) == 1:
        return "profile"
    sub = segs[1].lower()
    if sub in {"video", "photo"} and len(segs) >= 3:
        return "video"
    if sub == "live":
        return "user_live"
    if sub == "collection" and len(segs) >= 3:
        return "collection_videos"
    return None


def _infer_instagram(segs: tuple[str, ...]) -> str | None:
    if not segs:
        return None
    head = segs[0].lower()
    if head in {"p", "reel", "tv"} and len(segs) >= 2:
        return "post"
    if head == "reels":
        if len(segs) >= 3 and segs[1].lower() == "audio":
            return "audio_reels"
        return "trending" if len(segs) == 1 else "post"
    if head == "stories" and len(segs) >= 3 and segs[1].lower() == "highlights":
        return "highlight_detail"
    return "profile" if len(segs) == 1 else None


def _infer_youtube(host: str, segs: tuple[str, ...], query: str) -> str | None:
    if host == "youtu.be":
        return "video" if segs else None
    if not segs:
        return None
    head = segs[0].lower()
    if head == "watch" and "v" in parse_qs(query):
        return "video"
    if head == "shorts":
        return "trending" if len(segs) == 1 else "video"
    if head == "playlist" and "list" in parse_qs(query):
        return "playlist"
    if head == "post" and len(segs) >= 2:
        return "community_post"
    if head.startswith("@") or (head in {"channel", "c", "user"} and len(segs) >= 2):
        return "channel"
    return None


def _infer_facebook_section(head: str, segs: tuple[str, ...], query: str) -> str | None:
    if head == "ads" and len(segs) >= 2 and segs[1].lower() == "library":
        return "ad" if "id" in parse_qs(query) else None
    if head == "marketplace" and len(segs) >= 3 and segs[1].lower() == "item":
        return "marketplace_item"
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
    if (section := _infer_facebook_section(head, segs, query)) is not None:
        return section
    if head in {"reel", "watch", "share", "permalink.php", "story.php"}:
        return "post"
    if len(segs) >= 2 and segs[1].lower() in {"posts", "videos", "reel", "photos"}:
        return "post"
    return "profile" if len(segs) == 1 else None


def _infer_linkedin(segs: tuple[str, ...]) -> str | None:
    if len(segs) < 2:
        return None
    mapping = {
        "in": "profile",
        "company": "company",
        "school": "company",
        "posts": "post",
        "feed": "post",
        "jobs": "job",
        "ad-library": "ad",
    }
    return mapping.get(segs[0].lower())


def _infer_github(segs: tuple[str, ...]) -> str | None:
    if not segs:
        return None
    if segs[0].lower() == "trending":
        if len(segs) >= 2 and segs[1].lower() == "developers":
            return "trending_developers"
        return "trending_repositories"
    return "profile" if len(segs) == 1 else "repository"


def _infer_twitter(segs: tuple[str, ...]) -> str | None:
    if not segs:
        return None
    if segs[0].lower() == "i" and len(segs) >= 3 and segs[1].lower() == "communities":
        return "community"
    if len(segs) >= 3 and segs[1].lower() == "status":
        return "post"
    return "profile" if len(segs) == 1 else None


def _infer_reddit(host: str, segs: tuple[str, ...]) -> str | None:
    if host in {"redd.it", "v.redd.it"}:
        return "post" if segs else None
    if len(segs) < 2:
        return None
    head = segs[0].lower()
    if head in {"user", "u"}:
        return "profile"
    if head == "r":
        if len(segs) >= 4 and segs[2].lower() == "comments":
            return "post"
        return "subreddit"
    return None


def _infer_pinterest(host: str, segs: tuple[str, ...]) -> str | None:
    if host == "pin.it":
        return "pin" if segs else None
    if not segs:
        return None
    head = segs[0].lower()
    if head == "pin" and len(segs) >= 2:
        return "pin"
    if head == "ideas" and len(segs) >= 2:
        return "topic"
    if len(segs) == 1:
        return "profile"
    return "board" if len(segs) >= 2 else None


def _infer_media_platform(platform: str, host: str, segs: tuple[str, ...]) -> str | None:
    if platform == "spotify" and len(segs) >= 2:
        return {
            "user": "profile",
            "artist": "artist",
            "track": "track",
            "album": "album",
            "playlist": "playlist",
            "show": "podcast",
        }.get(segs[0].lower())
    if platform == "apple_music" and len(segs) >= 3:
        return {"artist": "artist", "album": "album", "song": "track"}.get(segs[1].lower())
    if platform == "soundcloud" and segs:
        return "artist" if len(segs) == 1 else "track"
    if platform == "twitch" and segs:
        if host == "clips.twitch.tv" or (len(segs) >= 3 and segs[1].lower() == "clip"):
            return "clip"
        return "profile"
    if platform == "kick" and segs:
        if len(segs) >= 3 and segs[1].lower() == "videos":
            return "video"
        if len(segs) >= 3 and segs[1].lower() == "clips":
            return "clip"
        return "follower_count"
    return None


def _infer_microblog_minor(platform: str, segs: tuple[str, ...]) -> str | None:
    if platform in {"threads", "truthsocial"}:
        if len(segs) >= 3 and segs[1].lower() in {"post", "posts"}:
            return "post"
        return "profile" if len(segs) == 1 else None
    if platform == "bluesky" and segs[0].lower() == "profile" and len(segs) >= 2:
        return "post" if len(segs) >= 4 and segs[2].lower() == "post" else "profile"
    if platform == "telegram":
        if segs[0].lower() == "s" and len(segs) >= 2:
            return "channel"
        return "post" if len(segs) >= 2 and segs[1].isdigit() else "channel"
    return None


def _infer_creator_minor(platform: str, segs: tuple[str, ...]) -> str | None:
    if platform == "snapchat":
        if segs[0].lower() == "spotlight" and len(segs) >= 2:
            return "spotlight"
        return "profile" if segs[0].lower() in {"add", "u"} and len(segs) >= 2 else None
    if platform == "cosmos":
        if segs[0].lower() == "e" and len(segs) >= 2:
            return "post"
        return "profile" if len(segs) == 1 else "cluster"
    if platform == "flickr":
        if segs[0].lower() == "people" and len(segs) >= 2:
            return "profile"
        if segs[0].lower() == "photos" and len(segs) >= 2:
            return "post" if len(segs) >= 3 else "profile"
        return None
    if platform == "kwai":
        return "post" if len(segs) >= 3 and segs[1].lower() == "video" else "profile"
    if platform == "rumble":
        return "videos" if segs[0].lower() in {"c", "user"} else "video"
    return None


def _infer_social_minor(platform: str, segs: tuple[str, ...]) -> str | None:
    if not segs:
        return None
    return _infer_microblog_minor(platform, segs) or _infer_creator_minor(platform, segs)


def infer_default_fetch_resource(platform: str, url: str) -> str | None:
    """Infer the default ScrapeCreators Fetch resource from a documented public URL."""
    parsed = urlsplit(url.strip())
    host = (parsed.hostname or "").lower()
    segs = _segs(parsed.path or "")
    if platform in _LINK_IN_BIO_PLATFORMS:
        return "link_in_bio" if segs else None
    if platform in _SINGLE_RESOURCE_PLATFORMS:
        return _SINGLE_RESOURCE_PLATFORMS[platform] if segs else None
    dispatch = {
        "tiktok": lambda: _infer_tiktok(host, segs),
        "instagram": lambda: _infer_instagram(segs),
        "youtube": lambda: _infer_youtube(host, segs, parsed.query),
        "facebook": lambda: _infer_facebook(host, segs, parsed.query),
        "linkedin": lambda: _infer_linkedin(segs),
        "github": lambda: _infer_github(segs),
        "twitter": lambda: _infer_twitter(segs),
        "reddit": lambda: _infer_reddit(host, segs),
        "pinterest": lambda: _infer_pinterest(host, segs),
    }
    if platform in dispatch:
        return dispatch[platform]()
    return _infer_media_platform(platform, host, segs) or _infer_social_minor(platform, segs)


def resolve_fetch_descriptor(
    url: str,
    *,
    platform: str | None = None,
    resource: str | None = None,
    values: Mapping[str, object] | None = None,
) -> ScrapeCreatorsRouteDescriptor:
    """Resolve and validate one Fetch route descriptor from URL + options."""
    url_platform = resolve_fetch_platform_for_url(url)
    if platform is not None and platform != url_platform:
        raise ValueError(
            f"providerOptions.scrapecreators.platform {platform!r} conflicts with "
            f"URL platform {url_platform!r}"
        )
    resolved_resource = resource or infer_default_fetch_resource(url_platform, url)
    if resolved_resource is None:
        raise ValueError(
            f"cannot infer default ScrapeCreators Fetch resource for {url_platform!r} URL; "
            "provide providerOptions.scrapecreators.resource or a canonical resource URL"
        )
    descriptor = FETCH_ROUTES.get((url_platform, resolved_resource))
    if descriptor is None:
        valid = sorted(r.resource for r in FETCH_ROUTES_BY_PLATFORM.get(url_platform, ()))
        raise ValueError(
            f"resource {resolved_resource!r} is not supported for ScrapeCreators fetch "
            f"platform {url_platform!r}; allowed: {', '.join(valid)}"
        )
    if values is not None:
        validate_options_for_descriptor(descriptor, values)
    return descriptor


def validate_standalone_fetch_options(
    platform: str | None,
    resource: str | None,
    values: Mapping[str, object],
) -> None:
    """Validate Fetch options before a URL is bound (catching invalid combos early)."""
    if values.get("allow_long_transcription") is True:
        raise ValueError(
            "allow_long_transcription=true is disabled because paid AI transcription "
            "has no enforceable upstream duration cap"
        )
    if values.get("cursor") is not None and values.get("page") is not None:
        raise ValueError("cursor and page cannot both be provided")
    if platform is not None and resource is not None:
        descriptor = FETCH_ROUTES.get((platform, resource))
        if descriptor is None:
            valid = sorted(r.resource for r in FETCH_ROUTES_BY_PLATFORM.get(platform, ()))
            raise ValueError(
                f"resource {resource!r} is not supported for ScrapeCreators fetch "
                f"platform {platform!r}; allowed: {', '.join(valid)}"
            )
        validate_options_for_descriptor(descriptor, values)
        return

    candidates = [
        route
        for route in FETCH_ROUTES.values()
        if (platform is None or route.platform == platform)
        and (resource is None or route.resource == resource)
    ]
    if not candidates:
        raise ValueError(
            f"no ScrapeCreators Fetch route matches platform={platform!r}, resource={resource!r}"
        )
    compatible: list[ScrapeCreatorsRouteDescriptor] = []
    last_error: ValueError | None = None
    for candidate in candidates:
        try:
            validate_options_for_descriptor(candidate, values, check_required=False)
            compatible.append(candidate)
        except ValueError as exc:
            last_error = exc
    if not compatible:
        raise ValueError(
            str(last_error)
            if last_error is not None
            else "incompatible ScrapeCreators Fetch option combination"
        )
    if len(compatible) == 1:
        validate_options_for_descriptor(compatible[0], values, check_required=True)
