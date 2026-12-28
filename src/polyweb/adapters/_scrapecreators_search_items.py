"""Pure item extraction and public-field projection for ScrapeCreators Search routes.

Maps items across all 40 GET (+ 2 JSON POST) ScrapeCreators Search discovery
routes into validated public URLs, titles, snippets, sources, timestamps, and
bounded sanitized metadata. Performs zero I/O and never leaks billing fields,
private contact details, secrets, or diagnostics.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Final
from urllib.parse import quote, quote_plus, urlsplit

from polyweb.adapters._scrapecreators_fetch_render import unwrap_twitter_fields
from polyweb.adapters._scrapecreators_support import (
    bound_public_metadata,
    canonicalize_public_url,
    clean_public_text,
    format_duration_ms,
    safe_public_http_url,
)
from polyweb.infrastructure.dates import parse_published_datetime
from polyweb.models.scrapecreators.descriptor import ScrapeCreatorsRouteDescriptor

__all__ = [
    "ExtractedSearchItem",
    "extract_collection_items",
    "project_search_item",
]

_MAX_TITLE_CHARS: Final[int] = 200
_MAX_SNIPPET_CHARS: Final[int] = 2_000
_MAX_SOURCE_CHARS: Final[int] = 120
_MAX_UNIX_SECONDS: Final[float] = 4_102_444_800.0  # 2100-01-01T00:00:00Z
_INTERNAL_LABEL_RE: Final = re.compile(r"(?:promotion|warehouse)_label_[A-Za-z0-9_-]+", re.I)

ExtractedSearchItem = tuple[str, str, str, str, datetime | None, float | None, dict[str, Any]]

_COLLECTION_KEYS_BY_ROUTE: Final[dict[str, tuple[str, ...]]] = {
    "apple_music.search.search": ("results",),
    "cosmos.search.search": ("items",),
    "facebook.search.ad_companies": ("searchResults", "companies", "results"),
    "facebook.search.ad_company_ads": ("results", "searchResults", "ads"),
    "facebook.search.ad_library": ("searchResults", "results", "ads"),
    "facebook.search.events": ("events",),
    "facebook.search.marketplace": ("listings", "items"),
    "facebook.search.marketplace_locations": ("locations",),
    "facebook.search.videos": ("videos",),
    "flickr.search.search": ("posts", "photos"),
    "google.search.ad_advertisers": ("advertisers", "websites"),
    "google.search.company_ads": ("ads",),
    "google.search.search": ("results",),
    "instagram.search.hashtag": ("posts", "reels"),
    "instagram.search.popular": ("posts",),
    "instagram.search.profiles": ("profiles", "users"),
    "instagram.search.reels": ("reels", "posts"),
    "instagram.search.search": ("users", "places", "hashtags", "keywords"),
    "linkedin.search.ads": ("ads",),
    "linkedin.search.jobs": ("jobs",),
    "linkedin.search.posts": ("posts",),
    "pinterest.search.search": ("pins",),
    "reddit.search.search": ("posts", "comments"),
    "reddit.search.subreddit": ("posts", "comments", "media"),
    "rumble.search.search": ("videos", "shorts", "lives", "channels", "playlists"),
    "spotify.search.search": (
        "topResultsV2",
        "tracksV2",
        "albumsV2",
        "artists",
        "playlists",
        "podcasts",
        "episodes",
        "audiobooks",
        "users",
        "genres",
    ),
    "threads.search.search": ("posts",),
    "threads.search.users": ("users",),
    "tiktok.ad_library.search": ("ads",),
    "tiktok.search.hashtag": ("aweme_list", "items"),
    "tiktok.search.keyword": ("search_item_list", "aweme_list", "items"),
    "tiktok.search.shop": ("products",),
    "tiktok.search.suggestions": ("suggestions",),
    "tiktok.search.top": ("items", "aweme_list", "search_item_list"),
    "tiktok.search.users": ("users", "user_list"),
    "twitter.search.posts": ("posts", "tweets"),
    "youtube.search.channel": ("videos", "shorts", "lives", "channels", "playlists", "shelves"),
    "youtube.search.hashtag": ("videos", "shorts"),
    "youtube.search.search": ("videos", "shorts", "lives", "channels", "playlists", "shelves"),
    "youtube.search.typeahead": ("suggestions",),
}

_DATA_WRAPPED_ROUTES: Final[frozenset[str]] = frozenset(
    {"apple_music.search.search", "youtube.search.typeahead"}
)
_SPOTIFY_KIND_MAP: Final[dict[str, str]] = {
    "album": "album",
    "artist": "artist",
    "audiobook": "audiobook",
    "episode": "episode",
    "genre": "genre",
    "playlist": "playlist",
    "podcast": "show",
    "show": "show",
    "track": "track",
    "user": "user",
}
_DATE_KEYS: Final[tuple[str, ...]] = (
    "publishedAt",
    "published_at",
    "publishedTime",
    "datePublished",
    "created_at_iso",
    "created_at",
    "createdAt",
    "date_posted",
    "taken_at",
    "publish_time",
    "creation_time",
    "start_date_string",
    "start_date",
    "start_timestamp",
    "lastShown",
    "last_shown_date",
    "firstShown",
    "first_shown_date",
    "create_time_utc",
    "create_time",
    "created_utc",
    "date",
    "posted_time_ago",
    "publishedTimeText",
    "relative_time_text",
    "listing_date_text",
)


def _first_str(mapping: Mapping[str, Any], *keys: str, max_chars: int | None = None) -> str | None:
    for key in keys:
        if (text := clean_public_text(mapping.get(key), max_chars=max_chars)) is not None:
            return text
    return None


def _raw_str(mapping: Mapping[str, Any], *keys: str) -> str | None:
    for key in keys:
        val: object = mapping.get(key)
        if isinstance(val, str):
            stripped = val.strip()
            if stripped:
                return stripped
        elif isinstance(val, int) and not isinstance(val, bool):
            return str(val)
    return None


def _first_int(mapping: Mapping[str, Any], *keys: str) -> int | None:
    for key in keys:
        val = mapping.get(key)
        if isinstance(val, int) and not isinstance(val, bool):
            return val
        if isinstance(val, str) and val.strip().isdigit():
            return int(val.strip())
    return None


def _first_bool(mapping: Mapping[str, Any], *keys: str) -> bool | None:
    for key in keys:
        val = mapping.get(key)
        if isinstance(val, bool):
            return val
    return None


def _nested_str(
    mapping: Mapping[str, Any], path: tuple[str, ...], *, max_chars: int | None = None
) -> str | None:
    cur: Any = mapping
    for part in path:
        if not isinstance(cur, Mapping):
            return None
        cur = cur.get(part)
    return clean_public_text(cur, max_chars=max_chars)


def _join_parts(*parts: str | None) -> str:
    return " · ".join(part for part in parts if part)


def _flatten_top_results(items: list[Any]) -> list[tuple[str, Any]]:
    flattened: list[tuple[str, Any]] = []
    for entry in items:
        if (
            isinstance(entry, Mapping)
            and isinstance(sub := entry.get("items"), list)
            and not any(entry.get(k) for k in ("uri", "id", "url", "item", "data"))
        ):
            flattened.extend(("topResultsV2", child) for child in sub)
        else:
            flattened.append(("topResultsV2", entry))
    return flattened


def _flatten_bucket(bucket: str, items: list[Any]) -> list[tuple[str, Any]]:
    if bucket == "topResultsV2":
        return _flatten_top_results(items)
    if bucket != "shelves":
        return [(bucket, item) for item in items]
    flattened: list[tuple[str, Any]] = []
    for shelf in items:
        if isinstance(shelf, Mapping) and isinstance(sub := shelf.get("items"), list):
            flattened.extend(("videos", entry) for entry in sub)
    return flattened


def extract_collection_items(
    payload: Mapping[str, Any],
    descriptor: ScrapeCreatorsRouteDescriptor,
) -> tuple[bool, list[tuple[str, Any]]]:
    """Extract tagged raw items for ``descriptor``, distinguishing missing keys from empty lists."""
    route_id = descriptor.normalizer or descriptor.route_id
    container: Mapping[str, Any] = payload
    if route_id in _DATA_WRAPPED_ROUTES and isinstance(data := payload.get("data"), Mapping):
        container = data
    keys = _COLLECTION_KEYS_BY_ROUTE.get(route_id, ("results", "items", "posts"))
    found = False
    collected: list[tuple[str, Any]] = []
    for key in keys:
        val = container.get(key)
        if isinstance(val, list):
            found = True
            collected.extend(_flatten_bucket(key, val))
    return found, collected


def _fb_snap(s: Mapping[str, Any], m: dict[str, Any]) -> None:
    def _t(v: object, mx: int = _MAX_SNIPPET_CHARS) -> str | None:
        r = clean_public_text(v.get("text") if isinstance(v, Mapping) else v, max_chars=mx)
        return (" ".join(re.sub(r"\{\{[^{}]*\}\}", "", r).split()) or None) if r else None

    bt, pts, ti = _t(s.get("body")), [], _t(s.get("title"), _MAX_TITLE_CHARS)
    for c in s["cards"][:10] if isinstance(s.get("cards"), list) else ():
        if isinstance(c, Mapping):
            ct, cb = _t(c.get("title"), _MAX_TITLE_CHARS), _t(c.get("body"), 400)
            ti = ti or ct
            pts.extend(x for x in (ct, cb) if x and x not in pts)
    if ti:
        m.setdefault("title", ti)
    if cap := _t(s.get("caption")):
        m.setdefault("caption", cap)
    cs = " · ".join(pts)
    if txt := f"{bt}\n{cs}" if bt and cs and cs not in bt else (bt or cs):
        m["description"] = txt[:_MAX_SNIPPET_CHARS]


def _unwrap_item(raw: Mapping[str, Any], route_id: str) -> dict[str, Any]:
    base: Mapping[str, Any] = raw
    for wrapper in ("aweme_info", "user_info"):
        if isinstance(inner := raw.get(wrapper), Mapping):
            base = inner
            break
    if route_id == "spotify.search.search":
        for w in ("item", "data"):
            if isinstance(inner := base.get(w), Mapping):
                base = inner
    merged = dict(base)
    if route_id == "twitter.search.posts":
        unwrap_twitter_fields(base, merged, "author")
    if isinstance(stats := base.get("statistics"), Mapping):
        merged.setdefault("play_count", _first_int(stats, "play_count"))
        merged.setdefault("like_count", _first_int(stats, "digg_count", "like_count"))
        merged.setdefault("comment_count", _first_int(stats, "comment_count"))
        merged.setdefault("share_count", _first_int(stats, "share_count"))
    if isinstance(snap := base.get("snapshot"), Mapping):
        _fb_snap(snap, merged)
    return merged


def _parse_unix_timestamp(value: float) -> datetime | None:
    if value != value or value <= 0:
        return None
    ts = value / 1000.0 if value > 1e12 else value
    if not (1.0 <= ts <= _MAX_UNIX_SECONDS):
        return None
    try:
        return datetime.fromtimestamp(ts, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _parse_datetime_value(value: object, *, reference: datetime | None) -> datetime | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return _parse_unix_timestamp(float(value))
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.isascii() and text.isdigit():
            return _parse_unix_timestamp(float(int(text)))
        parsed = parse_published_datetime(text, reference=reference)
        if parsed is None:
            return None
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    return None


def _extract_published_at(
    item: Mapping[str, Any], *, reference: datetime | None
) -> datetime | None:
    for key in _DATE_KEYS:
        if (parsed := _parse_datetime_value(item.get(key), reference=reference)) is not None:
            return parsed
    for nested_key in ("releaseDate", "publishDate", "date"):
        if (
            isinstance(sub := item.get(nested_key), Mapping)
            and (parsed := _parse_datetime_value(sub.get("isoString"), reference=reference))
            is not None
        ):
            return parsed
    return None


def _spotify_url(item: Mapping[str, Any], bucket: str) -> str | None:
    uri = _raw_str(item, "uri")
    if uri and uri.startswith("spotify:"):
        parts = uri.split(":")
        if len(parts) >= 3 and parts[2]:
            kind = _SPOTIFY_KIND_MAP.get(parts[1].lower(), parts[1].lower())
            return f"https://open.spotify.com/{quote(kind, safe='')}/{quote(parts[2], safe='')}"
    item_id = _raw_str(item, "id")
    if not item_id:
        return None
    raw_kind = (_raw_str(item, "__typename") or bucket.removesuffix("V2").rstrip("s")).lower()
    kind = _SPOTIFY_KIND_MAP.get(raw_kind, raw_kind)
    return f"https://open.spotify.com/{quote(kind, safe='')}/{quote(item_id, safe='')}"


_FB_SIMPLE_URL_TEMPLATES: Final[dict[str, tuple[tuple[str, ...], str]]] = {
    "facebook.search.ad_library": (
        ("ad_archive_id", "adArchiveID", "id"),
        "https://www.facebook.com/ads/library/?id={val}",
    ),
    "facebook.search.ad_company_ads": (
        ("ad_archive_id", "adArchiveID", "id"),
        "https://www.facebook.com/ads/library/?id={val}",
    ),
    "facebook.search.events": (("id",), "https://www.facebook.com/events/{val}"),
    "facebook.search.marketplace": (("id",), "https://www.facebook.com/marketplace/item/{val}"),
}


def _facebook_synth_url(item: Mapping[str, Any], route_id: str) -> str | None:
    if (tpl := _FB_SIMPLE_URL_TEMPLATES.get(route_id)) is not None and (
        val := _raw_str(item, *tpl[0])
    ):
        return tpl[1].format(val=quote(val, safe=""))
    if route_id == "facebook.search.ad_companies":
        if page_id := _raw_str(item, "page_id", "id"):
            q_id = quote(page_id, safe="")
            return (
                "https://www.facebook.com/ads/library/"
                f"?active_status=all&ad_type=all&country=ALL&view_all_page_id={q_id}"
            )
        if alias := _raw_str(item, "page_alias"):
            return f"https://www.facebook.com/{quote(alias, safe='')}"
    if route_id == "facebook.search.marketplace_locations":
        if pid := _raw_str(item, "page_id"):
            return f"https://www.facebook.com/marketplace/{quote(pid, safe='')}/"
        if name := _raw_str(item, "name"):
            return f"https://www.facebook.com/marketplace/?q={quote_plus(name)}"
    return None


def _tiktok_synth_url(item: Mapping[str, Any], route_id: str) -> str | None:
    if route_id == "tiktok.ad_library.search" and (ad_id := _raw_str(item, "ad_id", "id")):
        return f"https://library.tiktok.com/ads/detail/?ad_id={quote(ad_id, safe='')}"
    if route_id == "tiktok.search.shop" and (pid := _raw_str(item, "product_id", "id")):
        return f"https://shop.tiktok.com/product/{quote(pid, safe='')}"
    if route_id == "tiktok.search.users" and (uid := _raw_str(item, "unique_id", "username")):
        return f"https://www.tiktok.com/@{quote(uid.lstrip('@'), safe='')}"
    if route_id == "tiktok.search.suggestions" and (text := _raw_str(item, "text")):
        return f"https://www.tiktok.com/search?q={quote_plus(text)}"
    if aweme_id := _raw_str(item, "aweme_id", "id"):
        author = item.get("author")
        handle = _raw_str(author, "unique_id", "uniqueId") if isinstance(author, Mapping) else None
        if handle:
            q_handle = quote(handle.lstrip("@"), safe="")
            return f"https://www.tiktok.com/@{q_handle}/video/{quote(aweme_id, safe='')}"
    return None


def _youtube_synth_url(item: Mapping[str, Any], route_id: str, bucket: str) -> str | None:
    if route_id == "youtube.search.typeahead":
        if isinstance(ch := item.get("channel"), Mapping):
            if handle := _raw_str(ch, "handle"):
                return f"https://www.youtube.com/@{quote(handle.lstrip('@'), safe='')}"
            if cid := _raw_str(ch, "id"):
                return f"https://www.youtube.com/channel/{quote(cid, safe='')}"
        if text := _raw_str(item, "text"):
            return f"https://www.youtube.com/results?search_query={quote_plus(text)}"
        return None
    item_id = _raw_str(item, "id")
    if not item_id:
        return None
    if bucket == "playlists":
        return f"https://www.youtube.com/playlist?list={quote(item_id, safe='')}"
    if bucket == "channels":
        return f"https://www.youtube.com/channel/{quote(item_id, safe='')}"
    return f"https://www.youtube.com/watch?v={quote(item_id, safe='')}"


def _instagram_synth_url(item: Mapping[str, Any], bucket: str) -> str | None:
    if user := _raw_str(item, "username"):
        return f"https://www.instagram.com/{quote(user.lstrip('@'), safe='')}/"
    if sc := _raw_str(item, "shortcode"):
        return f"https://www.instagram.com/p/{quote(sc, safe='')}/"
    if bucket == "places" and (pid := _raw_str(item, "id")):
        return f"https://www.instagram.com/explore/locations/{quote(pid, safe='')}/"
    if bucket == "hashtags" and (tag := _raw_str(item, "name")):
        return f"https://www.instagram.com/explore/tags/{quote(tag.lstrip('#'), safe='')}/"
    if bucket == "keywords" and (kw := _raw_str(item, "name")):
        return f"https://www.instagram.com/explore/search/keyword/?q={quote_plus(kw)}"
    return None


def _threads_synth_url(item: Mapping[str, Any]) -> str | None:
    if user := _raw_str(item, "username"):
        return f"https://www.threads.net/@{quote(user.lstrip('@'), safe='')}"
    code = _raw_str(item, "code")
    author = item.get("user")
    u = _raw_str(author, "username") if isinstance(author, Mapping) else None
    if u and code:
        return (
            f"https://www.threads.net/@{quote(u.lstrip('@'), safe='')}/post/{quote(code, safe='')}"
        )
    return None


def _google_synth_url(item: Mapping[str, Any], route_id: str) -> str | None:
    if route_id == "google.search.ad_advertisers":
        if adv_id := _raw_str(item, "advertiser_id"):
            return f"https://adstransparency.google.com/advertiser/{quote(adv_id, safe='')}"
        if domain := _raw_str(item, "domain"):
            return f"https://{domain}"
        return None
    adv, cr = _raw_str(item, "advertiserId"), _raw_str(item, "creativeId")
    if adv and cr:
        return (
            "https://adstransparency.google.com/advertiser/"
            f"{quote(adv, safe='')}/creative/{quote(cr, safe='')}"
        )
    return None


_ID_URL_TEMPLATES: Final[dict[str, tuple[tuple[str, ...], str]]] = {
    "linkedin.search.ads": (("id",), "https://www.linkedin.com/ad-library/detail/{val}"),
    "linkedin.search.jobs": (("id",), "https://www.linkedin.com/jobs/view/{val}"),
    "twitter.search.posts": (("rest_id", "id"), "https://x.com/i/web/status/{val}"),
    "pinterest.search.search": (("id",), "https://www.pinterest.com/pin/{val}/"),
    "cosmos.search.search": (("id",), "https://www.cosmos.so/e/{val}"),
}


def _social_synth_url(item: Mapping[str, Any], route_id: str, bucket: str) -> str | None:
    if route_id.startswith("google."):
        return _google_synth_url(item, route_id)
    if route_id.startswith("instagram."):
        return _instagram_synth_url(item, bucket)
    if route_id.startswith("threads."):
        return _threads_synth_url(item)
    if (tpl := _ID_URL_TEMPLATES.get(route_id)) is not None and (val := _raw_str(item, *tpl[0])):
        return tpl[1].format(val=quote(val, safe=""))
    return None


def _explicit_item_url(item: Mapping[str, Any], route_id: str) -> tuple[bool, str | None]:
    if route_id == "tiktok.search.shop" and isinstance(seo := item.get("seo_url"), Mapping):
        cand: object = seo.get("canonical_url")
        if isinstance(cand, str) and (stripped_cand := cand.strip()):
            return True, stripped_cand
    for key in ("url", "adUrl", "event_url"):
        val: object = item.get(key)
        if isinstance(val, str) and (stripped_val := val.strip()):
            return True, stripped_val
    perm: object = item.get("permalink")
    if isinstance(perm, str) and (stripped := perm.strip()):
        if route_id.startswith("reddit.") and stripped.startswith("/"):
            return True, f"https://www.reddit.com{stripped}"
        return True, stripped
    return False, None


def _resolve_item_url(item: Mapping[str, Any], route_id: str, bucket: str) -> str | None:
    has_explicit, raw_url = _explicit_item_url(item, route_id)
    if has_explicit:
        safe = safe_public_http_url(raw_url)
        return canonicalize_public_url(safe) if safe is not None else None

    synth: str | None = None
    if route_id == "spotify.search.search":
        synth = _spotify_url(item, bucket)
    elif route_id.startswith("facebook."):
        synth = _facebook_synth_url(item, route_id)
    elif route_id.startswith("tiktok."):
        synth = _tiktok_synth_url(item, route_id)
    elif route_id.startswith("youtube."):
        synth = _youtube_synth_url(item, route_id, bucket)
    else:
        synth = _social_synth_url(item, route_id, bucket)

    safe = safe_public_http_url(synth)
    return canonicalize_public_url(safe) if safe is not None else None


def _extract_caption_or_body(item: Mapping[str, Any], *, platform: str = "") -> str | None:
    raw_caption = item.get("caption")
    if isinstance(raw_caption, Mapping) and (
        text := clean_public_text(raw_caption.get("text"), max_chars=_MAX_SNIPPET_CHARS)
    ):
        return text
    return _first_str(
        item,
        "description",
        "snippet",
        "selftext",
        "body",
        "full_text",
        "caption",
        "desc",
        "biography",
        "google_description",
        "product_description",
        "auto_alt_text",
        *(("signature",) if platform == "tiktok" else ()),
        "subtitle",
        "text",
        max_chars=_MAX_SNIPPET_CHARS,
    )


def _nested_entity_source(item: Mapping[str, Any]) -> str | None:
    for key in (
        "channel",
        "company",
        "author",
        "owner",
        "pinner",
        "user",
        "seller_info",
        "publisher",
    ):
        val = item.get(key)
        if isinstance(val, str) and (txt := clean_public_text(val, max_chars=_MAX_SOURCE_CHARS)):
            return txt
        if isinstance(val, Mapping) and (
            name := _first_str(
                val,
                "title",
                "name",
                "shop_name",
                "full_name",
                "fullName",
                "username",
                "unique_id",
                "handle",
                "nickname",
                max_chars=_MAX_SOURCE_CHARS,
            )
        ):
            return name
    return None


def _sp_owner(item: Mapping[str, Any]) -> str | None:
    owner = item.get("ownerV2")
    if not isinstance(owner, Mapping):
        return None
    inner = owner.get("data")
    target = inner if isinstance(inner, Mapping) else owner
    return _first_str(target, "name", "username", max_chars=_MAX_SOURCE_CHARS)


def _sp_artists(item: Mapping[str, Any]) -> str | None:
    seq = raw.get("items") if isinstance(raw := item.get("artists"), Mapping) else raw
    if isinstance(seq, list):
        ok = [a for a in seq[:3] if isinstance(a, Mapping)]
        nm = [_nested_str(a, ("profile", "name")) or _first_str(a, "name") for a in ok]
        if joined := ", ".join(filter(None, nm))[:_MAX_SOURCE_CHARS]:
            return joined
    return _sp_owner(item)


def _extract_source(
    item: Mapping[str, Any], descriptor: ScrapeCreatorsRouteDescriptor, url: str
) -> str:
    if descriptor.route_id == "google.search.search":
        return (
            _first_str(item, "source", max_chars=_MAX_SOURCE_CHARS)
            or (urlsplit(url).hostname or descriptor.platform)[:_MAX_SOURCE_CHARS]
        )
    if descriptor.platform == "reddit":
        sub = item.get("subreddit")
        sub_name = _first_str(sub, "name") if isinstance(sub, Mapping) else clean_public_text(sub)
        if sub_name:
            return f"r/{sub_name}"[:_MAX_SOURCE_CHARS]
    if descriptor.platform == "pinterest" and (pn := _nested_entity_source(item)):
        return pn
    if descriptor.platform == "spotify" and (sp := _sp_artists(item)):
        return sp
    direct = _first_str(
        item,
        "advertiserName",
        "advertiser_name",
        "advertiser",
        "page_name",
        "artist_name",
        "poster",
        "source",
        "domain",
        max_chars=_MAX_SOURCE_CHARS,
    )
    if direct and not (descriptor.platform == "pinterest" and direct.lower() == "uploaded by user"):
        return direct
    if (nested := _nested_entity_source(item)) is not None:
        return nested
    if descriptor.platform == "twitter":
        segs = [s for s in urlsplit(url).path.split("/") if s]
        if len(segs) >= 2 and segs[0].lower() != "i":
            return segs[0][:_MAX_SOURCE_CHARS]
    return descriptor.platform


def _extract_price_text(item: Mapping[str, Any]) -> str | None:
    if isinstance(price := item.get("price"), Mapping):
        amt = _first_str(price, "formatted_amount", "amount")
        cur = _first_str(price, "currency")
        return f"{cur} {amt}" if amt and cur and cur not in amt else amt
    if isinstance(info := item.get("product_price_info"), Mapping):
        return _first_str(info, "sale_price_format", "original_price_format")
    return _first_str(item, "price")


def _extract_title(item: Mapping[str, Any], body: str | None, fallback: str) -> str:
    direct = _first_str(
        item,
        "title",
        "headline",
        "name",
        "full_name",
        "nickname",
        "grid_title",
        "displayName",
        "text",
        max_chars=_MAX_TITLE_CHARS,
    )
    if direct:
        return direct
    if nested := _nested_str(item, ("profile", "name"), max_chars=_MAX_TITLE_CHARS):
        return nested
    if username := _first_str(item, "username", "unique_id", max_chars=_MAX_TITLE_CHARS - 1):
        return f"@{username.lstrip('@')}"
    if body:
        return body.splitlines()[0][:_MAX_TITLE_CHARS].rstrip()
    adv = _first_str(item, "advertiserName", "page_name", "advertiser_name", max_chars=200)
    return adv or fallback[:_MAX_TITLE_CHARS]


def _pub(val: str | None) -> str | None:
    return None if val is None or _INTERNAL_LABEL_RE.search(val) else val


def _fallback_snip(item: Mapping[str, Any], rid: str, bucket: str, src: str) -> str:
    if rid == "spotify.search.search":
        kind = (_first_str(item, "__typename") or bucket.removesuffix("V2").rstrip("s")).lower()
        d, dt = item.get("duration"), item.get("date")
        ms = _first_int(d, "totalMilliseconds") if isinstance(d, Mapping) else None
        dur = format_duration_ms(ms)
        yr = str(y) if isinstance(dt, Mapping) and (y := _first_int(dt, "year")) else None
        alb, who = _nested_str(item, ("albumOfTrack", "name")), src if src != "spotify" else None
        return _join_parts(who, alb, dur, yr) or f"Spotify {kind}"
    u, fl = _first_str(item, "unique_id", "username"), _first_int(item, "follower_count")
    at, fl_s = f"@{u.lstrip('@')}" if u else None, f"{fl:,} followers" if fl is not None else None
    v = "Verified" if _first_bool(item, "is_verified", "verified") else None
    if rid == "tiktok.search.users":
        av = _first_int(item, "aweme_count")
        vr = _first_str(item, "custom_verify", "enterprise_verify_reason")
        vs = f"{av:,} videos" if av is not None else None
        return _join_parts(at, vr, fl_s, vs) or "TikTok user"
    if rid == "threads.search.users":
        return _join_parts(at, v) or "Threads user"
    if rid not in {"instagram.search.search", "instagram.search.profiles"}:
        return src if src != rid.split(".", 1)[0] else ""
    if bucket in {"hashtags", "keywords", "places"}:
        val = _first_str(item, "city", "title", "name")
        val = f"#{val.lstrip('#')}" if bucket == "hashtags" and val else val
        return _join_parts(val, f"Instagram {bucket[:-1]}")
    role = "Instagram profile" if rid == "instagram.search.profiles" else "Instagram user"
    return _join_parts(at, v, fl_s, role)


def _extract_snippet(
    item: Mapping[str, Any],
    body: str | None,
    descriptor: ScrapeCreatorsRouteDescriptor,
    source: str,
    bucket: str,
) -> str:
    if body:
        return body
    price = _extract_price_text(item)
    location = _first_str(item, "location", "city", "region") or _nested_str(
        item, ("location", "city")
    )
    summary = _join_parts(
        _pub(_first_str(item, "day_time_sentence", "category", "kind", "format", "product_label")),
        _nested_str(item, ("event_place", "name")),
        _nested_str(item, ("social_context", "text")),
        price,
        location,
        _first_str(item, "viewCountText", "lengthText", "duration", "posted_time_ago"),
    )
    if summary:
        return summary[:_MAX_SNIPPET_CHARS]
    if descriptor.resource in {"suggestions", "typeahead"} and (txt := _first_str(item, "text")):
        return f"{descriptor.platform} suggestion: {txt}"
    return _fallback_snip(item, descriptor.normalizer or descriptor.route_id, bucket, source)


def _extract_score(item: Mapping[str, Any]) -> float | None:
    raw = item.get("score")
    if isinstance(raw, float) and 0.0 <= raw <= 1.0:
        return raw
    return None


def _build_item_metadata(
    item: Mapping[str, Any],
    descriptor: ScrapeCreatorsRouteDescriptor,
    bucket: str,
    source: str,
) -> dict[str, Any]:
    author: str | None = source if source != descriptor.platform else None
    if descriptor.platform == "reddit":
        au = item.get("author")
        ok = isinstance(au, Mapping)
        author = _first_str(au, "name", "username") if ok else clean_public_text(au)
    raw_meta: dict[str, Any] = {
        "platform": descriptor.platform,
        "resource": descriptor.resource,
        "result_type": _first_str(item, "type", "kind", "__typename", "media_type") or bucket,
        "id": _first_str(
            item,
            "id",
            "post_id",
            "aweme_id",
            "rest_id",
            "product_id",
            "ad_archive_id",
            "ad_id",
            "creativeId",
            "advertiser_id",
            "advertiserId",
            "page_id",
            "uid",
            "shortcode",
        ),
        "author": author,
        "price": _extract_price_text(item),
        "region": _first_str(item, "region", "country"),
        "language": _first_str(item, "language", "desc_language"),
        "location": _first_str(item, "location", "city") or _nested_str(item, ("location", "city")),
        "format": _first_str(item, "format", "creativeType", "adType"),
        "is_active": _first_bool(item, "is_active", "isActive"),
        "is_verified": _first_bool(item, "is_verified", "verified"),
        "views": _first_int(item, "viewCountInt", "view_count", "play_count", "impression"),
        "likes": _first_int(
            item, "likeCount", "like_count", "favorite_count", "likes", "score", "votes", "ups"
        ),
        "comments": _first_int(item, "commentCount", "comment_count", "num_comments"),
        "shares": _first_int(item, "share_count", "retweet_count"),
        "followers": _first_int(item, "follower_count", "followers_count"),
        "duration_seconds": _first_int(item, "lengthSeconds"),
        "duration_ms": _first_int(item, "duration_ms"),
        "category": _pub(_first_str(item, "category", "category_id", "category_name")),
        "publisher_platform": item.get("publisher_platform"),
        "regions": item.get("regions"),
        "variations": item.get("variations"),
        "source_url": safe_public_http_url(item.get("source_url")),
    }
    return bound_public_metadata(raw_meta)


def project_search_item(
    raw: Mapping[str, Any],
    *,
    descriptor: ScrapeCreatorsRouteDescriptor,
    bucket: str,
    reference: datetime | None,
) -> ExtractedSearchItem | None:
    """Project one raw ScrapeCreators Search item, or return ``None`` if its URL is invalid."""
    route_id = descriptor.normalizer or descriptor.route_id
    item = _unwrap_item(raw, route_id)
    url = _resolve_item_url(item, route_id, bucket)
    if url is None:
        return None
    source = _extract_source(item, descriptor, url)
    body = _extract_caption_or_body(item, platform=descriptor.platform)
    title = _extract_title(item, body, fallback=source or descriptor.platform)
    snippet = _extract_snippet(item, body, descriptor, source, bucket)
    published_at = _extract_published_at(item, reference=reference)
    score = _extract_score(item)
    metadata = _build_item_metadata(item, descriptor, bucket, source)
    return title, url, snippet, source, published_at, score, metadata
