"""Deterministic Markdown rendering and public-field projection for ScrapeCreators Fetch.

Pure projection helpers split by document family (transcripts, comments,
profiles, link-in-bio, audience, collections/feeds, single items). Never
follows links, downloads assets, or exposes billing/contact/secret/diagnostic
fields.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any, Final

from polyweb.adapters._scrapecreators_support import clean_public_text, safe_public_http_url
from polyweb.models.scrapecreators.descriptor import ScrapeCreatorsRouteDescriptor

__all__ = [
    "RenderedDocument",
    "render_audience",
    "render_collection",
    "render_comments",
    "render_item",
    "render_link_in_bio",
    "render_profile",
    "render_transcript",
]

_MAX_MARKDOWN_ITEMS: Final[int] = 50
_MAX_METADATA_ITEMS: Final[int] = 20
_MAX_TITLE_CHARS: Final[int] = 200
_PLATFORM_LABELS: Final[dict[str, str]] = {
    "apple_music": "Apple Music",
    "github": "GitHub",
    "linkedin": "LinkedIn",
    "soundcloud": "SoundCloud",
    "tiktok": "TikTok",
    "truthsocial": "Truth Social",
    "youtube": "YouTube",
}


def _platform_label(platform: str) -> str:
    return _PLATFORM_LABELS.get(platform, platform.replace("_", " ").title())


def _cap_title(value: str) -> str:
    return value[:_MAX_TITLE_CHARS].rstrip() if len(value) > _MAX_TITLE_CHARS else value


def _default_title(descriptor: ScrapeCreatorsRouteDescriptor) -> str:
    return f"{_platform_label(descriptor.platform)} {descriptor.resource.replace('_', ' ').title()}"


RenderedDocument = tuple[str | None, str, dict[str, Any]]


def _first_str(mapping: Mapping[str, Any], *keys: str, max_chars: int | None = None) -> str | None:
    for key in keys:
        if (text := clean_public_text(mapping.get(key), max_chars=max_chars)) is not None:
            return text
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


def _nested_str(mapping: Mapping[str, Any], path: tuple[str, ...]) -> str | None:
    cur: Any = mapping
    for part in path:
        if not isinstance(cur, Mapping):
            return None
        cur = cur.get(part)
    return clean_public_text(cur)


def _format_facts(pairs: Sequence[tuple[str, Any]]) -> list[str]:
    return [
        f"- **{label}:** {value}" for label, value in pairs if value is not None and value != ""
    ]


def _render_sections(
    title: str | None,
    facts: Sequence[tuple[str, Any]],
    body_blocks: Sequence[str],
    fallback_title: str,
) -> str:
    heading = title or fallback_title
    parts: list[str] = [f"# {heading}"]
    fact_lines = _format_facts(facts)
    if fact_lines:
        parts.append("\n".join(fact_lines))
    parts.extend(block for block in body_blocks if block.strip())
    return "\n\n".join(parts)


def _safe_links(raw_links: Any) -> list[str]:
    if not isinstance(raw_links, list):
        return []
    out: list[str] = []
    for item in raw_links:
        cand = item.get("url") if isinstance(item, Mapping) else item
        if (url := safe_public_http_url(cand)) is not None and url not in out:
            out.append(url)
        if len(out) >= _MAX_METADATA_ITEMS:
            break
    return out


def _transcript_segments(raw_segments: Sequence[Any]) -> tuple[list[str], int | None]:
    lines: list[str] = []
    max_end_ms: int | None = None
    for seg in raw_segments:
        if not isinstance(seg, Mapping):
            continue
        text = clean_public_text(seg.get("text"))
        if not text:
            continue
        ts = clean_public_text(seg.get("startTimeText"))
        lines.append(f"[{ts}] {text}" if ts else text)
        end_ms = _first_int(seg, "endMs", "end_ms")
        if end_ms is not None and (max_end_ms is None or end_ms > max_end_ms):
            max_end_ms = end_ms
    duration_s = math.ceil(max_end_ms / 1000) if max_end_ms is not None and max_end_ms > 0 else None
    return lines, duration_s


def _extract_transcript_body(payload: Mapping[str, Any]) -> tuple[str | None, int | None, int]:
    only_text = _first_str(payload, "transcript_only_text")
    raw_tr = payload.get("transcript")
    if isinstance(raw_tr, list):
        lines, dur_s = _transcript_segments(raw_tr)
        body = "\n".join(lines) if lines else only_text
        return body, dur_s, len(lines)
    if isinstance(raw_tr, str):
        text = clean_public_text(raw_tr)
        return text, None, 1 if text else 0
    if only_text:
        return only_text, None, 1
    raw_list = payload.get("transcripts")
    if isinstance(raw_list, list):
        parts = [
            t
            for item in raw_list
            if isinstance(item, Mapping) and (t := clean_public_text(item.get("text")))
        ]
        return ("\n\n".join(parts) if parts else None), None, len(parts)
    data = payload.get("data")
    if isinstance(data, Mapping):
        return _extract_transcript_body(data)
    return None, None, 0


def render_transcript(
    payload: Mapping[str, Any], descriptor: ScrapeCreatorsRouteDescriptor
) -> RenderedDocument:
    """Render any ScrapeCreators transcript response into Markdown and bounded metadata."""
    body_text, duration_s, segment_count = _extract_transcript_body(payload)
    unavailable = payload.get("transcriptNotAvailable") is True or not body_text
    language = _first_str(payload, "language")
    video_id = _first_str(payload, "videoId", "video_id", "id")
    source = _first_str(payload, "transcript_source")
    raw_tracks = payload.get("captionTracks")
    caption_langs = (
        [
            lang
            for track in raw_tracks
            if isinstance(track, Mapping)
            and (lang := clean_public_text(track.get("languageCode"))) is not None
        ]
        if isinstance(raw_tracks, list)
        else []
    )
    title = (
        _first_str(payload, "title", max_chars=_MAX_TITLE_CHARS)
        or f"{_platform_label(descriptor.platform)} Transcript"
    )
    facts = [
        ("Language", language),
        ("Video ID", video_id),
        ("Duration (s)", duration_s),
        ("Transcript Source", source),
        ("Caption Languages", ", ".join(caption_langs) if caption_langs else None),
    ]
    md_body = [body_text] if body_text and not unavailable else ["No transcript available."]
    content = _render_sections(title, facts, md_body, title)
    meta: dict[str, Any] = {
        "transcript_available": not unavailable,
        "language": language,
        "video_id": video_id,
        "duration_seconds": duration_s,
        "segment_count": segment_count,
        "transcript_source": source,
        "caption_languages": caption_langs or None,
    }
    return title, content, meta


def _extract_reply_items(raw: Any) -> list[Any] | None:
    items = raw.get("items") if isinstance(raw, Mapping) else raw
    return items if isinstance(items, list) else None


def _comment_summary(item: Mapping[str, Any]) -> dict[str, Any] | None:
    text = _first_str(item, "body", "text", "content", "comment", max_chars=500)
    if not text:
        return None
    author = _first_str(item, "author", "username") or _nested_str(item, ("user", "username"))
    score = _first_int(item, "score", "comment_like_count", "like_count", "likes")
    replies = _extract_reply_items(item.get("replies"))
    reply_count = (
        len(replies)
        if replies is not None
        else _first_int(item, "child_comment_count", "reply_count")
    )
    summary: dict[str, Any] = {
        "id": _first_str(item, "id", "cid"),
        "author": author,
        "text": text,
        "score": score,
        "reply_count": reply_count,
    }
    return {k: v for k, v in summary.items() if v is not None}


def _reply_lines(entry: Mapping[str, Any], *, depth: int = 1) -> list[str]:
    raw_reps = _extract_reply_items(entry.get("replies")) if depth <= 3 else None
    if not raw_reps:
        return []
    lines: list[str] = []
    for rep in raw_reps[:5]:
        if isinstance(rep, Mapping) and (s := _comment_summary(rep)) is not None:
            who = f"**{s['author']}**" if "author" in s else "Reply"
            pts = f" ({s['score']} pts)" if "score" in s else ""
            lines.append(f"{'  ' * depth}- {who}{pts}: {s['text']}")
            lines.extend(_reply_lines(rep, depth=depth + 1))
    return lines


def _collect_comments(raw_comments: Any) -> tuple[list[dict[str, Any]], list[str]]:
    summaries: list[dict[str, Any]] = []
    lines: list[str] = []
    if not isinstance(raw_comments, list):
        return summaries, lines
    for entry in raw_comments[:_MAX_MARKDOWN_ITEMS]:
        if not isinstance(entry, Mapping):
            continue
        summary = _comment_summary(entry)
        if summary is None:
            continue
        if len(summaries) < _MAX_METADATA_ITEMS:
            summaries.append(summary)
        prefix = f"**{summary['author']}**" if "author" in summary else "Comment"
        score_txt = f" ({summary['score']} pts)" if "score" in summary else ""
        lines.append(f"- {prefix}{score_txt}: {summary['text']}")
        lines.extend(_reply_lines(entry))
    return summaries, lines


def render_comments(
    payload: Mapping[str, Any], descriptor: ScrapeCreatorsRouteDescriptor
) -> RenderedDocument:
    """Render comments or comment replies with optional parent post context."""
    raw_comments = (
        payload.get("comments")
        or _extract_reply_items(payload.get("replies"))
        or payload.get("items")
        or []
    )
    post = payload.get("post") if isinstance(payload.get("post"), Mapping) else None
    title = (
        _first_str(post, "title", max_chars=200)
        if post is not None
        else _first_str(payload, "title", max_chars=200)
    ) or f"{_platform_label(descriptor.platform)} Comments"
    blocks: list[str] = []
    if post is not None and (post_body := _first_str(post, "selftext", "description", "text")):
        blocks.append(post_body)

    summaries, comment_lines = _collect_comments(raw_comments)
    blocks.append(
        "## Comments\n\n" + "\n".join(comment_lines) if comment_lines else "No comments returned."
    )

    count = _first_int(payload, "comment_count", "total")
    if count is None:
        count = len(raw_comments) if isinstance(raw_comments, list) else 0
    facts = [
        ("Subreddit", _first_str(post, "subreddit") if post else None),
        ("Author", _first_str(post, "author") if post else None),
        ("Comments Returned", count),
    ]
    content = _render_sections(title, facts, blocks, title)
    meta: dict[str, Any] = {
        "comment_count": count,
        "post_id": _first_str(post, "id") if post else _first_str(payload, "post_id"),
        "subreddit": _first_str(post, "subreddit") if post else None,
        "comments": summaries or None,
    }
    return title, content, meta


_PROFILE_SUBPATHS: Final[dict[str, tuple[tuple[str, ...], ...]]] = {
    "instagram": (("data", "user"),),
    "twitter": (("legacy",), ("core",), ("location",)),
    "tiktok": (("user",), ("stats",)),
    "snapchat": (("userProfile",),),
    "spotify": (("profile",),),
}


def _merge_subpaths(payload: Mapping[str, Any], paths: Sequence[tuple[str, ...]]) -> dict[str, Any]:
    merged: dict[str, Any] = dict(payload)
    for path in paths:
        cur: Any = payload
        for key in path:
            cur = cur.get(key) if isinstance(cur, Mapping) else None
        if isinstance(cur, Mapping):
            merged.update(cur)
    return merged


def _unwrap_profile(payload: Mapping[str, Any], platform: str) -> dict[str, Any]:
    return _merge_subpaths(payload, _PROFILE_SUBPATHS.get(platform, ()))


def _profile_followers(src: Mapping[str, Any]) -> int | None:
    direct = _first_int(
        src,
        "followers",
        "followerCount",
        "follower_count",
        "followers_count",
        "followersCount",
        "subscriberCount",
        "subscriber_count",
        "subscribers",
    )
    if direct is not None:
        return direct
    if isinstance(edge := src.get("edge_followed_by"), Mapping):
        return _first_int(edge, "count")
    if isinstance(stats := src.get("stats"), Mapping):
        return _first_int(stats, "followers", "followerCount", "monthlyListeners")
    return None


def _profile_following(src: Mapping[str, Any]) -> int | None:
    direct = _first_int(
        src, "following", "followingCount", "following_count", "friends_count", "followsCount"
    )
    if direct is not None:
        return direct
    if isinstance(edge := src.get("edge_follow"), Mapping):
        return _first_int(edge, "count")
    return None


def render_profile(
    payload: Mapping[str, Any], descriptor: ScrapeCreatorsRouteDescriptor
) -> RenderedDocument:
    """Render profiles, channels, companies, groups, communities, and artists."""
    src = _unwrap_profile(payload, descriptor.platform)
    handle = _first_str(src, "handle", "username", "screen_name", "uniqueId", "login", "acct")
    title = _cap_title(
        _first_str(
            src,
            "name",
            "displayName",
            "display_name",
            "full_name",
            "nickname",
            "title",
            max_chars=_MAX_TITLE_CHARS,
        )
        or (f"@{handle}" if handle else None)
        or _default_title(descriptor)
    )
    bio = _first_str(
        src,
        "description",
        "biography",
        "bio",
        "pageIntro",
        "about",
        "signature",
        "headline",
        "note",
    )
    followers = _profile_followers(src)
    following = _profile_following(src)
    posts_count = _first_int(
        src,
        "videoCount",
        "video_count",
        "statuses_count",
        "postsCount",
        "post_count",
        "media_count",
        "public_repos",
        "pin_count",
    )
    likes = _first_int(src, "likeCount", "like_count", "heart", "heartCount")
    verified = _first_bool(src, "isVerified", "is_verified", "verified", "is_blue_verified")
    category = _first_str(src, "category", "industry", "type")
    location = _first_str(src, "headquarters", "location", "country")
    website = safe_public_http_url(src.get("website") or src.get("external_url") or src.get("blog"))
    links = _safe_links(src.get("links") or src.get("bio_links"))

    facts = [
        ("Handle", f"@{handle}" if handle else None),
        ("Verified", verified),
        ("Followers / Subscribers", followers),
        ("Following", following),
        ("Posts / Videos", posts_count),
        ("Likes", likes),
        ("Category / Industry", category),
        ("Location", location),
        ("Website", website),
    ]
    blocks: list[str] = []
    if bio:
        blocks.append(bio)
    if links:
        blocks.append("## Public Links\n\n" + "\n".join(f"- {u}" for u in links[:10]))
    if isinstance(lb := src.get("lastBroadcast"), Mapping) and (
        lb_title := _first_str(lb, "title")
    ):
        blocks.append(f"## Last Broadcast\n\n{lb_title}")
    content = _render_sections(title, facts, blocks, title)
    meta: dict[str, Any] = {
        "id": _first_str(src, "id", "channelId", "rest_id", "pk", "subreddit_id"),
        "handle": handle,
        "name": title,
        "verified": verified,
        "followers": followers,
        "following": following,
        "posts_count": posts_count,
        "likes": likes,
        "category": category,
        "location": location,
        "website": website,
        "links": links or None,
    }
    return title, content, meta


def render_link_in_bio(
    payload: Mapping[str, Any], descriptor: ScrapeCreatorsRouteDescriptor
) -> RenderedDocument:
    """Render Linktree/Komi/Pillar/Linkbio/Linkme pages with sanitized public links."""
    username = _first_str(payload, "username", "handle", "name")
    title = _cap_title(
        _first_str(payload, "title", "name", max_chars=_MAX_TITLE_CHARS)
        or (
            f"@{username} ({_platform_label(descriptor.platform)})"
            if username
            else _platform_label(descriptor.platform)
        )
    )
    desc = _first_str(payload, "description", "bio")
    raw_links_val = payload.get("links")
    raw_links: list[Any] = raw_links_val if isinstance(raw_links_val, list) else []
    rendered_links: list[dict[str, Any]] = []
    md_links: list[str] = []
    for item in raw_links[:_MAX_MARKDOWN_ITEMS]:
        if not isinstance(item, Mapping):
            continue
        url = safe_public_http_url(item.get("url") or item.get("href"))
        if url is None:
            continue
        label = _first_str(item, "title", "label", "name") or url
        md_links.append(f"- [{label}]({url})")
        if len(rendered_links) < _MAX_METADATA_ITEMS:
            rendered_links.append({"title": label, "url": url})

    blocks: list[str] = []
    if desc:
        blocks.append(desc)
    if md_links:
        blocks.append("## Links\n\n" + "\n".join(md_links))
    content = _render_sections(title, [("Handle", username)], blocks, title)
    meta: dict[str, Any] = {
        "username": username,
        "link_count": len(rendered_links),
        "links": rendered_links or None,
        "verticals": payload.get("verticals"),
    }
    return title, content, meta


def render_audience(
    payload: Mapping[str, Any], descriptor: ScrapeCreatorsRouteDescriptor
) -> RenderedDocument:
    """Render TikTok audience demographics breakdown."""
    locs = payload.get("audienceLocations")
    title = f"{_platform_label(descriptor.platform)} Audience"
    rows: list[dict[str, Any]] = []
    lines: list[str] = []
    if isinstance(locs, list):
        for entry in locs[:_MAX_METADATA_ITEMS]:
            if not isinstance(entry, Mapping):
                continue
            country = _first_str(entry, "country", "countryCode")
            code = _first_str(entry, "countryCode")
            pct = entry.get("percentage")
            cnt = _first_int(entry, "count")
            if country:
                pct_str = f" ({pct}%)" if isinstance(pct, (int, float)) else ""
                cnt_str = f" — {cnt}" if cnt is not None else ""
                lines.append(f"- {country}{pct_str}{cnt_str}")
                rows.append(
                    {
                        k: v
                        for k, v in (
                            ("country", country),
                            ("country_code", code),
                            ("percentage", pct),
                            ("count", cnt),
                        )
                        if v is not None
                    }
                )
    blocks = ["## Top Locations\n\n" + "\n".join(lines)] if lines else ["No audience data."]
    return title, _render_sections(title, [], blocks, title), {"audience_locations": rows or None}


_ITEM_SUBPATHS: Final[dict[str, tuple[tuple[str, ...], ...]]] = {
    "bluesky": (("post",),),
    "github": (("repository",),),
    "instagram": (("data", "xdt_shortcode_media"),),
    "tiktok": (("aweme_detail",), ("aweme_detail", "statistics")),
    "twitter": (("legacy",),),
}


def _unwrap_item(payload: Mapping[str, Any], platform: str) -> dict[str, Any]:
    merged = _merge_subpaths(payload, _ITEM_SUBPATHS.get(platform, ()))
    if platform == "twitter" and isinstance(views := payload.get("views"), Mapping):
        merged["view_count"] = _first_int(views, "count")
    if platform == "facebook" and isinstance(snap := payload.get("snapshot"), Mapping):
        merged.setdefault("title", snap.get("title"))
        if isinstance(body := snap.get("body"), Mapping):
            merged.setdefault("description", body.get("text"))
    return merged


def _item_author(src: Mapping[str, Any]) -> str | None:
    if (direct := _first_str(src, "author_name", "pageName", "uploader")) is not None:
        return direct
    for key in ("author", "pinner", "owner", "channel", "firstArtist"):
        val = src.get(key)
        if isinstance(val, str) and (txt := clean_public_text(val)):
            return txt
        if isinstance(val, Mapping):
            name = _first_str(val, "name", "fullName", "username", "title", "login")
            if name:
                return name
            if (
                isinstance(items := val.get("items"), list)
                and items
                and isinstance(first := items[0], Mapping)
                and (an := _nested_str(first, ("profile", "name")))
            ):
                return an
    return None


def _item_price(src: Mapping[str, Any]) -> str | None:
    raw = src.get("price")
    if isinstance(raw, str):
        return clean_public_text(raw)
    if isinstance(raw, Mapping):
        amt = _first_str(raw, "formatted_amount", "amount")
        cur = _first_str(raw, "currency")
        if amt and cur and cur not in amt:
            return f"{cur} {amt}"
        return amt
    return None


def render_item(
    payload: Mapping[str, Any], descriptor: ScrapeCreatorsRouteDescriptor
) -> RenderedDocument:
    """Render a single post, video, pin, ad, job, listing, event, track, or repository."""
    src = _unwrap_item(payload, descriptor.platform)
    author = _item_author(src)
    body = _first_str(
        src,
        "full_text",
        "selftext",
        "caption",
        "description",
        "text",
        "desc",
        "content",
    )
    title = _first_str(src, "title", "name", "headline", "full_name", max_chars=200)
    if title is None and body:
        title = body.splitlines()[0][:120]
    if title is None:
        title = _default_title(descriptor)
    views = _first_int(src, "viewCountInt", "view_count", "play_count", "playcount", "views")
    likes = _first_int(
        src,
        "likeCountInt",
        "like_count",
        "likeCount",
        "favorite_count",
        "score",
        "stargazers_count",
    )
    comments = _first_int(
        src, "commentCountInt", "comment_count", "commentCount", "num_comments", "reply_count"
    )
    shares = _first_int(src, "share_count", "shareCount", "retweet_count", "repinCount")
    published = _first_str(
        src,
        "created_at_iso",
        "created_at",
        "createdAt",
        "datePublished",
        "publishDate",
        "date_posted",
        "startDateString",
        "day_time_sentence",
        "listing_date_text",
    )
    price = _item_price(src)
    ad_active = _first_bool(src, "isActive", "is_active")
    inline_tr, _, _ = _extract_transcript_body(payload)

    item_id = _first_str(
        src,
        "id",
        "rest_id",
        "post_id",
        "aweme_id",
        "entityId",
        "adArchiveID",
        "creativeId",
        "shortcode",
    )
    fmt = _first_str(src, "format")
    facts = [
        ("Author / Source", author),
        ("ID", item_id),
        ("Format", fmt),
        ("Published / Schedule", published),
        ("Price", price),
        ("Active", ad_active),
        ("Views / Plays", views),
        ("Likes / Score", likes),
        ("Comments", comments),
        ("Shares / Repins", shares),
        ("Subreddit", _first_str(src, "subreddit")),
        ("Location", _first_str(src, "location_text", "location_name", "city")),
    ]
    blocks: list[str] = []
    if body and body != title:
        blocks.append(body)
    if inline_tr:
        blocks.append(f"## Transcript\n\n{inline_tr}")
    content = _render_sections(title, facts, blocks, title)
    meta: dict[str, Any] = {
        "id": item_id,
        "author": author,
        "published_at": published,
        "price": price,
        "is_active": ad_active,
        "views": views,
        "likes": likes,
        "comments": comments,
        "shares": shares,
        "subreddit": _first_str(src, "subreddit"),
        "format": fmt,
    }
    return title, content, meta


_COLLECTION_KEYS: Final[tuple[str, ...]] = (
    "posts",
    "videos",
    "aweme_list",
    "tweets",
    "events",
    "pins",
    "boards",
    "products",
    "reviews",
    "repositories",
    "pull_requests",
    "tracks",
    "episodes",
    "reels",
    "photos",
    "highlights",
    "items",
    "listings",
    "users",
    "followers",
    "following",
    "lists",
    "curations",
    "trendingPicks",
    "data",
)


def _collection_item_summary(item: Mapping[str, Any]) -> dict[str, Any] | None:
    title = _first_str(item, "title", "name", "headline", "full_name", "username", max_chars=200)
    text = _first_str(
        item, "selftext", "description", "text", "caption", "full_text", "desc", max_chars=300
    )
    url = safe_public_http_url(item.get("url") or item.get("event_url") or item.get("permalink"))
    if title is None and text is None and url is None:
        return None
    summary: dict[str, Any] = {
        "id": _first_str(item, "id", "post_id", "aweme_id"),
        "title": title,
        "text": text if text != title else None,
        "url": url,
        "author": _item_author(item),
        "score": _first_int(item, "score", "like_count", "likeCount", "viewCountInt"),
    }
    return {k: v for k, v in summary.items() if v is not None}


def _first_collection_list(payload: Mapping[str, Any]) -> list[Any]:
    for key in _COLLECTION_KEYS:
        cand = payload.get(key)
        if isinstance(cand, list) and cand:
            return cand
    return []


def _collect_item_summaries(raw_items: Sequence[Any]) -> tuple[list[dict[str, Any]], list[str]]:
    summaries: list[dict[str, Any]] = []
    lines: list[str] = []
    for entry in raw_items[:_MAX_MARKDOWN_ITEMS]:
        if not isinstance(entry, Mapping):
            continue
        summary = _collection_item_summary(entry)
        if summary is None:
            continue
        if len(summaries) < _MAX_METADATA_ITEMS:
            summaries.append(summary)
        label = summary.get("title") or summary.get("text") or summary.get("url") or "Item"
        suffix = f" — {summary['text']}" if summary.get("title") and summary.get("text") else ""
        lines.append(f"- {label}{suffix}")
    return summaries, lines


def render_collection(
    payload: Mapping[str, Any], descriptor: ScrapeCreatorsRouteDescriptor
) -> RenderedDocument:
    """Render feeds, subreddits, events, playlists, shops, repositories, and trending lists."""
    title = _cap_title(
        _first_str(payload, "title", "name", "display_name", max_chars=_MAX_TITLE_CHARS)
        or _default_title(descriptor)
    )
    desc = _first_str(payload, "description", "bio")
    raw_items = _first_collection_list(payload)
    summaries, lines = _collect_item_summaries(raw_items)

    blocks: list[str] = [desc] if desc else []
    if lines:
        blocks.append("## Items\n\n" + "\n".join(lines))
    elif not desc:
        blocks.append("No items returned.")
    is_top = _first_bool(payload, "isTopCreator")
    facts = [("Item Count", len(raw_items)), ("Top Creator", is_top)]
    content = _render_sections(title, facts, blocks, title)
    meta: dict[str, Any] = {
        "item_count": len(raw_items),
        "is_top_creator": is_top,
        "items": summaries or None,
    }
    return title, content, meta
