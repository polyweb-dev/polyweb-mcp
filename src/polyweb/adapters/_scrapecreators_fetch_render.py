"""Deterministic Markdown rendering and public-field projection for ScrapeCreators Fetch.

Pure projection helpers split by document family (transcripts, comments,
profiles, link-in-bio, audience, collections/feeds, single items). Never
follows links, downloads assets, or exposes billing/contact/secret/diagnostic
fields.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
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
    "unwrap_twitter_fields",
]

_MAX_MARKDOWN_ITEMS: Final[int] = 50
_MAX_METADATA_ITEMS: Final[int] = 20
_MAX_TITLE_CHARS: Final[int] = 200
_MAX_UNIX_S: Final[float] = 4_102_444_800.0
_SAFE_CODE_RE: Final = re.compile(r"^[A-Za-z0-9_-]{4,64}$")
_STRIP_EMBED_RE: Final = re.compile(r"<(script|style)\b[^>]*>.*?</\1\s*>", re.I | re.S)
_NOTE_PATH: Final = ("note_tweet", "note_tweet_results", "result", "text")
_TEXT_PATHS: Final = (_NOTE_PATH, ("caption", "text"), ("record", "text"))


def _k(raw: str) -> tuple[str, ...]:
    return tuple(raw.split())


_AUTHOR_KEYS: Final = _k(
    "name displayName display_name fullName full_name nickname "
    "username unique_id uniqueId handle acct title login"
)
_SHARE_KEYS: Final = _k("share_count shareCount retweet_count repostCount reblogs_count repinCount")
_CM_SCORE: Final = _k(
    "score digg_count reaction_count comment_like_count like_count likeCount likes"
)
_CM_KEYS: Final = _k(
    "commentCountInt comment_count commentCount num_comments reply_count replyCount replies_count"
)
_PRICE_KEYS: Final = _k("formatted_amount real_price format_price sale_price_format amount")
_FEED_TITLE: Final = _k("title name headline full_name nickname username unique_id")
_FEED_TEXT: Final = _k(
    "selftext description text caption full_text desc review_text content signature"
)
_FEED_SCORE: Final = _k(
    "score likeCountInt like_count likeCount digg_count "
    "favorite_count favourites_count reaction_count viewCountInt"
)
_FEED_DATE: Final = _k(
    "created_at_iso created_at createdAt create_time_utc publishedAt date_posted"
)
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


def _map(mapping: Mapping[str, Any], key: str) -> Mapping[str, Any] | None:
    return val if isinstance(val := mapping.get(key), Mapping) else None


def _dig(mapping: Mapping[str, Any], path: tuple[str, ...]) -> Any:
    cur: Any = mapping
    for part in path:
        if not isinstance(cur, Mapping):
            return None
        cur = cur.get(part)
    return cur


def _nested_str(
    mapping: Mapping[str, Any], path: tuple[str, ...], *, max_chars: int | None = None
) -> str | None:
    return clean_public_text(_dig(mapping, path), max_chars=max_chars)


def _extract_unix_ts(src: Mapping[str, Any]) -> str | None:
    for key in ("creation_time", "taken_at", "taken_at_timestamp", "create_time"):
        if isinstance(val := src.get(key), str) and (cleaned := clean_public_text(val)):
            return cleaned
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            ts = float(val) / 1000.0 if float(val) > 1e12 else float(val)
            if ts == ts and 1.0 <= ts <= _MAX_UNIX_S:
                return datetime.fromtimestamp(ts, tz=UTC).isoformat().replace("+00:00", "Z")
    return None


def _extract_nested_text(src: Mapping[str, Any], *, max_chars: int | None = None) -> str | None:
    return next((t for p in _TEXT_PATHS if (t := _nested_str(src, p, max_chars=max_chars))), None)


def _extract_media_fallback(src: Mapping[str, Any]) -> str | None:
    if not isinstance(atts := src.get("media_attachments"), list) or not atts:
        return None
    maps = [a for a in atts if isinstance(a, Mapping)]
    if descs := [d for a in maps if (d := clean_public_text(a.get("description"), max_chars=240))]:
        return "; ".join(descs[:3])
    kinds = dict.fromkeys(k for a in maps if (k := clean_public_text(a.get("type"))))
    return f"[{len(atts)} {', '.join(kinds) or 'media'} attachment{'s' if len(atts) != 1 else ''}]"


def _extract_embed_html_summary(raw_html: object) -> tuple[str | None, int | None]:
    if not isinstance(raw_html, str) or not raw_html.strip():
        return None, None
    nbytes = len(raw_html.encode("utf-8"))
    text = clean_public_text(_STRIP_EMBED_RE.sub(" ", raw_html), max_chars=2_000)
    return text or f"Embed HTML returned ({nbytes} bytes).", nbytes


def unwrap_twitter_fields(src: Mapping[str, Any], dst: dict[str, Any], author_key: str) -> None:
    """Merge Twitter legacy, full note_tweet text, views, and screen name."""
    if leg := _map(src, "legacy"):
        dst.update(leg)
    if note := _nested_str(src, _NOTE_PATH):
        dst["full_text"] = note
    if isinstance(u := _dig(src, ("core", "user_results", "result")), Mapping):
        who = _nested_str(u, ("core", "screen_name")) or _nested_str(u, ("legacy", "screen_name"))
        if who := who or _nested_str(u, ("core", "name")):
            dst.setdefault(author_key, who)
    if (views := _map(src, "views")) and (vc := _first_int(views, "count")) is not None:
        dst["view_count"] = vc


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


def _comment_replies(entry: Mapping[str, Any]) -> list[Any] | None:
    return _extract_reply_items(entry.get("replies") or entry.get("reply_comment"))


def _comment_stats(
    src: Mapping[str, Any], item: Mapping[str, Any], replies: list[Any] | None
) -> dict[str, Any]:
    eng = _map(src, "engagement")
    score = _first_int(src, *_CM_SCORE)
    if score is None and eng:
        score = _first_int(eng, "likes", "like_count")
    rc = _first_int(src, *_k("reply_comment_total child_comment_count reply_count replyCount"))
    if rc is None and eng:
        rc = _first_int(eng, "replies", "reply_count")
    vals = [x for x in (rc, len(replies) if replies is not None else None) if x is not None]
    out: dict[str, Any] = {"score": score, "reply_count": max(vals) if vals else None}
    for k in ("feedback_id", "expansion_token", "repliesContinuationToken"):
        if (v := _first_str(item, k, max_chars=1_000)) is not None:
            out[k] = v
    more = _map(rep, "more") if (rep := _map(item, "replies")) else None
    cur = _first_str(more, "cursor", max_chars=1_000) if more else None
    if more and more.get("has_more") not in (False, 0) and cur and cur != "null":
        out["reply_cursor"] = cur
    return out


def _comment_summary(item: Mapping[str, Any]) -> dict[str, Any] | None:
    src = item["post"] if isinstance(item.get("post"), Mapping) else item
    k_txt = ("body", "text", "content", "comment", "replyText")
    text = _extract_nested_text(src, max_chars=500) or _first_str(src, *k_txt, max_chars=500)
    if not (text := text or _first_str(item, *k_txt, max_chars=500)):
        return None
    summary: dict[str, Any] = {
        "id": _first_str(src, "id", "cid", "pk") or _first_str(item, "id", "cid", "pk"),
        "author": _item_author(src) or _first_str(src, "username", "replyPosterDisplayName"),
        "text": text,
        **_comment_stats(src, item, _comment_replies(item)),
    }
    return {k: v for k, v in summary.items() if v is not None}


def _reply_lines(entry: Mapping[str, Any], *, depth: int = 1) -> list[str]:
    raw_reps = _comment_replies(entry) if depth <= 3 else None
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

    returned = len(summaries)
    total = _first_int(payload, "comment_count", "num_comments", "total")
    if total is None and post is not None:
        total = _first_int(post, "comment_count", "num_comments", "total")
    distinct_total = total if total is not None and total > returned else None
    facts = [
        ("Subreddit", _first_str(post, "subreddit") if post else None),
        ("Author", _item_author(post) if post else None),
        ("Comments Returned", returned),
        ("Total Comments", distinct_total),
    ]
    content = _render_sections(title, facts, blocks, title)
    meta: dict[str, Any] = {
        "comment_count": returned,
        "total_comments": distinct_total,
        "post_id": _first_str(post, "id") if post else _first_str(payload, "post_id"),
        "feedback_id": _first_str(payload, "feedback_id"),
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
    handle = handle.lstrip("@") or None if handle else None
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
    if posts_count is None and isinstance(edge := src.get("edge_owner_to_timeline_media"), Mapping):
        posts_count = _first_int(edge, "count")
    embed_src = src.get("html") if descriptor.resource == "embed" or bio is None else None
    embed_summary, embed_bytes = _extract_embed_html_summary(embed_src)
    likes = _first_int(src, "likeCount", "like_count", "heart", "heartCount")
    verified = _first_bool(src, "isVerified", "is_verified", "verified", "is_blue_verified")
    category = _first_str(src, "category", "industry", "type")
    location = _first_str(src, "headquarters", "location", "country")
    region = _first_str(src, "region")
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
        ("Region", region),
        ("Website", website),
    ]
    blocks: list[str] = []
    if bio:
        blocks.append(bio)
    elif embed_summary:
        blocks.append(embed_summary)
    if links:
        blocks.append("## Public Links\n\n" + "\n".join(f"- {u}" for u in links[:10]))
    if isinstance(lb := src.get("lastBroadcast"), Mapping) and (
        lb_title := _first_str(lb, "title")
    ):
        blocks.append(f"## Last Broadcast\n\n{lb_title}")
    content = _render_sections(title, facts, blocks, title)
    meta: dict[str, Any] = {
        "id": _first_str(src, "rest_id", "id", "channelId", "pk", "subreddit_id"),
        "handle": handle,
        "name": title,
        "verified": verified,
        "followers": followers,
        "following": following,
        "posts_count": posts_count,
        "likes": likes,
        "category": category,
        "location": location,
        "region": region,
        "embed_html_bytes": embed_bytes,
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
    "bluesky": (("post",), ("post", "record")),
    "github": (("repository",),),
    "instagram": (("data", "xdt_shortcode_media"),),
    "threads": (("post",),),
    "tiktok": (("aweme_detail",), ("aweme_detail", "statistics")),
    "twitter": (("legacy",),),
}


def _unwrap_tiktok_item(payload: Mapping[str, Any], dst: dict[str, Any]) -> None:
    if music := _map(payload, "music_info"):
        dst.update(music)
        if id_str := _first_str(music, "id_str"):
            dst["id"] = id_str
        if not dst.get("author") and (own := _first_str(music, "owner_nickname", "owner_handle")):
            dst["author_name"] = own
    if pinfo := _map(payload, "product_info"):
        dst.update(pinfo)
        dst.update(_map(pinfo, "product_base") or {})
        shop = _map(pinfo, "shop_info") or _map(payload, "shop_info")
        if shop and (s := _first_str(shop, "name", "shop_name")):
            dst.setdefault("author_name", s)
    if uinfo := _map(payload, "liveRoomUserInfo"):
        if user := _map(uinfo, "user"):
            dst.setdefault("author", user)
        dst.update(_map(uinfo, "liveRoom") or {})
    if room := _map(payload, "liveRoom"):
        dst.update(room)
        rs = _map(room, "liveRoomStats")
        if rs and (vc := _first_int(rs, "userCount", "viewer_count")) is not None:
            dst.setdefault("view_count", vc)


def _unwrap_instagram_item(dst: dict[str, Any]) -> None:
    edges = _dig(dst, ("edge_media_to_caption", "edges"))
    e0 = edges[0] if isinstance(edges, list) and edges and isinstance(edges[0], Mapping) else None
    if e0 and (t := _nested_str(e0, ("node", "text"))):
        dst.setdefault("caption", t)
    if (vp := _first_int(dst, "video_play_count")) is not None:
        dst.setdefault("play_count", vp)
    ig = (("like_count", "edge_media_preview_like"), ("comment_count", "edge_media_to_comment"))
    for k, ek in (*ig, ("comment_count", "edge_media_to_parent_comment")):
        if (em := _map(dst, ek)) and (cnt := _first_int(em, "count")) is not None:
            dst.setdefault(k, cnt)


def _unwrap_item(payload: Mapping[str, Any], platform: str) -> dict[str, Any]:
    merged = _merge_subpaths(payload, _ITEM_SUBPATHS.get(platform, ()))
    if platform == "facebook" and isinstance(snap := payload.get("snapshot"), Mapping):
        merged.setdefault("title", snap.get("title"))
        if isinstance(body := snap.get("body"), Mapping):
            merged.setdefault("description", body.get("text"))
    elif platform == "instagram":
        _unwrap_instagram_item(merged)
    elif platform == "twitter":
        unwrap_twitter_fields(payload, merged, "author_name")
    elif platform == "tiktok":
        _unwrap_tiktok_item(payload, merged)
    elif platform == "threads" and (tpai := _map(merged, "text_post_app_info")):
        for k, tk in (("reply_count", "direct_reply_count"), ("share_count", "repost_count")):
            if (cnt := _first_int(tpai, tk)) is not None:
                merged.setdefault(k, cnt)
    return merged


def _item_author(src: Mapping[str, Any]) -> str | None:
    direct = _first_str(src, "author_name", "pageName", "uploader", "reviewer_name")
    if direct is not None:
        return direct
    for key in ("author", "user", "account", "pinner", "owner", "channel", "firstArtist"):
        val = src.get(key)
        if isinstance(val, str) and (txt := clean_public_text(val)):
            return txt
        if isinstance(val, Mapping):
            if name := _first_str(val, *_AUTHOR_KEYS):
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
        amt = _first_str(raw, *_PRICE_KEYS)
        cur = _first_str(raw, "currency")
        if amt and cur and cur not in amt:
            return f"{cur} {amt}"
        return amt
    return None


def _sponsor_row(entry: Any) -> tuple[Any, str] | None:
    if isinstance(entry, str) and (n := clean_public_text(entry, max_chars=200)):
        return n, f"- {n}"
    if not isinstance(entry, Mapping):
        return None
    n = _first_str(entry, "name", "sponsor", "brand", "title", "domain", max_chars=200)
    r = _first_str(entry, "reason", "description", "summary", "confidence", max_chars=300)
    u = safe_public_http_url(entry.get("url") or entry.get("website") or entry.get("link"))
    if not (n or u or r):
        return None
    row = {k: v for k, v in (("name", n), ("url", u), ("reason", r)) if v is not None}
    tail = (f" ({u})" if n and u else "") + (f" — {r}" if r else "")
    return row, f"- {n or u or 'Sponsor'}{tail}"


def _render_youtube_sponsors(payload: Mapping[str, Any]) -> RenderedDocument:
    vid = _first_str(payload, "videoId", "video_id", "id")
    title = _first_str(payload, "title", max_chars=200) or "YouTube Sponsors"
    det = _map(payload, "sponsorDetection")
    raw = payload.get("suspectedSponsors") or (det.get("sponsors") if det else None)
    rows = [r for e in (raw[:20] if isinstance(raw, list) else ()) if (r := _sponsor_row(e))]
    sponsors, lines = [r[0] for r in rows], [r[1] for r in rows]
    has_sp = _first_bool(det, "hasSponsor", "has_sponsor", "detected") if det else None
    if has_sp is None and (sponsors or det is not None or "suspectedSponsors" in payload):
        has_sp = bool(sponsors)
    det_s = _first_str(det, "summary", "reason", "explanation", max_chars=500) if det else None
    summary = det_s or clean_public_text(payload.get("sponsorDetection"), max_chars=500)
    facts = [("Video ID", vid), ("Sponsor Detected", has_sp), ("Suspected Sponsors", len(sponsors))]
    body = "## Suspected Sponsors\n\n" + "\n".join(lines) if lines else "No sponsors detected."
    meta: dict[str, Any] = {"video_id": vid, "has_sponsor": has_sp, "sponsor_count": len(sponsors)}
    meta |= {"suspected_sponsors": sponsors or None, "sponsor_detection_summary": summary}
    return title, _render_sections(title, facts, [b for b in (summary, body) if b], title), meta


def render_item(
    payload: Mapping[str, Any], descriptor: ScrapeCreatorsRouteDescriptor
) -> RenderedDocument:
    """Render a single post, video, pin, ad, job, listing, event, track, or repository."""
    if descriptor.route_id == "youtube.sponsors":
        return _render_youtube_sponsors(payload)
    src = _unwrap_item(payload, descriptor.platform)
    author = _item_author(src)
    body = _extract_nested_text(src)
    if body is None:
        body = _first_str(
            src,
            "full_text",
            "selftext",
            "caption",
            "description",
            "text",
            "desc",
            "content",
            "message",
        ) or _extract_media_fallback(src)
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
        *_k("digg_count reactionCount reaction_count"),
        "favorite_count",
        "favourites_count",
        "score",
        "stargazers_count",
    )
    comments = _first_int(src, *_CM_KEYS)
    shares = _first_int(src, *_SHARE_KEYS)
    published = _first_str(
        src,
        "created_at_iso",
        "created_at",
        "createdAt",
        "create_time_utc",
        "datePublished",
        "publishDate",
        "date_posted",
        "startDateString",
        "day_time_sentence",
        "listing_date_text",
    ) or _extract_unix_ts(src)
    price = _item_price(src)
    ad_active = _first_bool(src, "isActive", "is_active")
    is_live = _first_bool(src, "is_live", "isLive")
    inline_tr, _, _ = _extract_transcript_body(payload)

    item_id = _first_str(
        src,
        "rest_id",
        "id",
        "post_id",
        "aweme_id",
        "entityId",
        "adArchiveID",
        "creativeId",
        "shortcode",
        *_k("product_id roomId pk code cid"),
    )
    fmt = _first_str(src, "format")
    facts = [
        ("Author / Source", author),
        ("ID", item_id),
        ("Format", fmt),
        ("Published / Schedule", published),
        ("Price", price),
        ("Active", ad_active),
        ("Live", is_live),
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
    cm_summaries: list[dict[str, Any]] = []
    for key, heading in (("comments", "## Comments"), ("replies", "## Replies")):
        raw_cm = payload.get(key) if isinstance(payload.get(key), list) else src.get(key)
        if isinstance(raw_cm, list) and raw_cm and (res := _collect_comments(raw_cm))[1]:
            cm_summaries = res[0]
            blocks.append(f"{heading}\n\n" + "\n".join(res[1]))
            break
    content = _render_sections(title, facts, blocks, title)
    meta: dict[str, Any] = {
        "id": item_id,
        "author": author,
        "published_at": published,
        "price": price,
        "is_active": ad_active,
        "is_live": is_live,
        "views": views,
        "likes": likes,
        "comments": comments,
        "shares": shares,
        "subreddit": _first_str(src, "subreddit"),
        "format": fmt,
        "top_comments": cm_summaries or None,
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
    *_k("shorts playlists lives allVideos feed product_reviews activity developers followings"),
    "refinements",
    "data",
)


def _unwrap_feed_entry(item: Mapping[str, Any]) -> dict[str, Any]:
    sub = _map(item, "media") or _map(item, "post")
    base: Mapping[str, Any] = {**item, **sub} if sub else item
    dst = {**(_map(base, "record") or {}), **base}
    unwrap_twitter_fields(base, dst, "author_name")
    if stats := _map(base, "statistics"):
        for k in ("digg_count", "play_count", "comment_count", "share_count"):
            if (val := _first_int(stats, k)) is not None:
                dst.setdefault(k, val)
    return dst


def _feed_item_url(src: Mapping[str, Any], desc: ScrapeCreatorsRouteDescriptor) -> str | None:
    for k in ("url", "playlistUrl", "event_url", "permalink", "html_url"):
        if (u := safe_public_http_url(src.get(k))) is not None:
            return u
    code = _first_str(src, "code", "shortcode") if desc.platform == "instagram" else None
    if code and _SAFE_CODE_RE.fullmatch(code):
        is_r = desc.resource in {"reels", "audio_reels", "trending"} or src.get("media_type") == 2
        kind = "reel" if is_r or src.get("product_type") == "clips" else "p"
        return safe_public_http_url(f"https://www.instagram.com/{kind}/{code}/")
    uri = src.get("uri") if desc.platform == "bluesky" else None
    if isinstance(uri, str) and "/app.bsky.feed.post/" in uri:
        handle, rkey = _nested_str(src, ("author", "handle")), uri.rsplit("/", 1)[-1].strip()
        if handle and _SAFE_CODE_RE.fullmatch(rkey):
            return safe_public_http_url(f"https://bsky.app/profile/{handle}/post/{rkey}")
    return None


def _collection_item_summary(
    item: Mapping[str, Any], descriptor: ScrapeCreatorsRouteDescriptor
) -> dict[str, Any] | None:
    item = _unwrap_feed_entry(item)
    title = _first_str(item, *_FEED_TITLE, max_chars=200)
    text = (
        _extract_nested_text(item, max_chars=300)
        or _first_str(item, *_FEED_TEXT, max_chars=300)
        or _extract_media_fallback(item)
    )
    url = _feed_item_url(item, descriptor)
    if title is None and text is None and url is None:
        return None
    summary: dict[str, Any] = {
        "id": _first_str(item, *_k("rest_id id post_id aweme_id review_id pk cid uid")),
        "title": title,
        "text": text if text != title else None,
        "url": url,
        "author": _item_author(item),
        "published_at": _first_str(item, *_FEED_DATE) or _extract_unix_ts(item),
        "score": _first_int(item, *_FEED_SCORE),
        "video_count": _first_int(item, "videoCount", "video_count"),
        "rating": _first_int(item, "review_rating", "rating"),
        "comments": _first_int(item, *_CM_KEYS),
        "shares": _first_int(item, *_SHARE_KEYS),
    }
    return {k: v for k, v in summary.items() if v is not None}


def _first_collection_list(payload: Mapping[str, Any]) -> list[Any]:
    for key in _COLLECTION_KEYS:
        cand = payload.get(key)
        if isinstance(cand, list) and cand:
            return cand
    return []


def _collect_item_summaries(
    raw_items: Sequence[Any], descriptor: ScrapeCreatorsRouteDescriptor
) -> tuple[list[dict[str, Any]], list[str]]:
    summaries: list[dict[str, Any]] = []
    lines: list[str] = []
    for entry in raw_items[:_MAX_MARKDOWN_ITEMS]:
        if not isinstance(entry, Mapping):
            continue
        summary = _collection_item_summary(entry, descriptor)
        if summary is None:
            continue
        if len(summaries) < _MAX_METADATA_ITEMS:
            summaries.append(summary)
        label = summary.get("title") or summary.get("text") or summary.get("url") or "Item"
        who = "" if summary.get("title") else summary.get("author") or ""
        prefix = f"**{who}**: " if who and summary.get("text") else ""
        suffix = f" — {summary['text']}" if summary.get("title") and summary.get("text") else ""
        lines.append(f"- {prefix}{label}{suffix}")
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
    summaries, lines = _collect_item_summaries(raw_items, descriptor)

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
