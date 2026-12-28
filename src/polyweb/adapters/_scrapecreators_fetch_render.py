"""Deterministic Markdown rendering and public-field projection for ScrapeCreators Fetch.

Pure projection helpers split by document family (transcripts, comments,
profiles, link-in-bio, audience, collections/feeds, single items). Never
follows links, downloads assets, or exposes billing/contact/secret/diagnostic
fields.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Final
from urllib.parse import quote, unquote, urlsplit

from polyweb.adapters import _scrapecreators_support as _sup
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
_MAX_COMMENTS_META_BYTES: Final[int] = 13_500
_SAFE_CODE_RE: Final = re.compile(r"^[A-Za-z0-9_-]{4,64}$")
_SAFE_BSKY_HANDLE_RE: Final = re.compile(r"^[A-Za-z0-9._:-]{1,253}$")
_BAD_TOK_RE: Final = re.compile(r"[\x00-\x1f\x7f<>]")
_EMBED_TAG_RE: Final = re.compile(r"<(/?)(script|style)\b[^<>]*>", re.I)
_NOTE: Final = ("note_tweet", "note_tweet_results", "result", "text")
_TEXT_PATHS: Final = (_NOTE, ("caption", "text"), ("record", "text"))
_OPT_TOK: Final = ("feedback_id", "expansion_token", "repliesContinuationToken", "reply_cursor")
type _Route = ScrapeCreatorsRouteDescriptor
type _M = Mapping[str, Any]
type _D = dict[str, Any]
_K: Final[dict[str, tuple[str, ...]]] = {}
for _row in """
au name displayName display_name fullName full_name nickname title username unique_id
au uniqueId handle acct login
sh share_count shareCount retweet_count repostCount reblogs_count repinCount
ct body text content comment replyText
cs score digg_count reaction_count comment_like_count like_count likeCount likes
cr reply_comment_total child_comment_count reply_count replyCount
c commentCountInt comment_count commentCount num_comments reply_count replyCount replies_count
pr formatted_amount real_price format_price sale_price_format amount
ft title name headline full_name nickname username unique_id
fx selftext description text caption full_text desc review_text content
fi rest_id id post_id aweme_id review_id pk cid uid
fs score likeCountInt like_count likeCount digg_count favorite_count favourites_count
fs reactionCount reaction_count viewCountInt
fd created_at_iso created_at createdAt create_time_utc publishedAt publishTime date_posted
il digg_count reactionCount reaction_count favourites_count
ii product_id roomId pk code cid snapId
cl shorts playlists lives allVideos feed product_reviews activity developers followings
au slug
cs reactionCount
cr threadedReplyCount
fs likes_count stars_count stargazers_count viewCount playback_count
fd publishedTime datePublished publishedDate date
il likes_count stars_count
ii activityUrn contentUrn
cl feeds
ts creation_time publishTime taken_at taken_at_timestamp create_time created_utc uploadDateMs
ts created_at
ak channel_slug artist_name author user account pinner owner channel broadcaster
ak creator firstArtist artists
sk school schoolName school_name institution name
ck company companyName company_name organization name
dk degree degreeName degree_name fieldOfStudy
lp title name headline text description
""".strip().splitlines():
    _name, *_vals = _row.split()
    _K[_name] = (*_K.get(_name, ()), *_vals)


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


def _first_id(mapping: Mapping[str, Any], *keys: str) -> str | None:
    for key in keys:
        val = mapping.get(key)
        if isinstance(val, int) and not isinstance(val, bool):
            return str(val)
        if isinstance(val, str) and not _BAD_TOK_RE.search(val) and (t := clean_public_text(val)):
            return t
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


def _nested_str(m: Mapping[str, Any], path: tuple[str, ...], mx: int | None = None) -> str | None:
    return clean_public_text(_dig(m, path), max_chars=mx)


def _first_num(mapping: Mapping[str, Any], *keys: str) -> int | float | None:
    for v in (mapping.get(k) for k in keys):
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
            return v
        if isinstance(v, str) and re.fullmatch(r"-?\d+(?:\.\d+)?", s := v.strip()):
            return float(s) if "." in s else int(s)
    return None


def _extract_unix_ts(src: Mapping[str, Any]) -> str | None:
    for key in _K["ts"]:
        if isinstance(val := src.get(key), str) and (cleaned := clean_public_text(val)):
            if not (cleaned.isascii() and cleaned.isdigit() and len(cleaned) <= 16):
                return cleaned
            val = int(cleaned)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and abs(val) <= 10**16:
            ts = float(val) / 1000.0 if float(val) > 1e12 else float(val)
            if math.isfinite(ts) and 1.0 <= ts <= 4_102_444_800.0:
                return datetime.fromtimestamp(ts, tz=UTC).isoformat().replace("+00:00", "Z")
    return None


def _extract_nested_text(src: Mapping[str, Any], *, max_chars: int | None = None) -> str | None:
    return next((t for p in _TEXT_PATHS if (t := _nested_str(src, p, max_chars))), None)


def _sig(platform: str) -> tuple[str, ...]:
    return ("signature",) if platform == "tiktok" else ()


def _extract_media_fallback(src: Mapping[str, Any]) -> str | None:
    if not isinstance(atts := src.get("media_attachments"), list) or not atts:
        return None
    maps = [a for a in atts if isinstance(a, Mapping)]
    if descs := [d for a in maps if (d := clean_public_text(a.get("description"), max_chars=240))]:
        return "; ".join(descs[:3])
    kinds = ", ".join(dict.fromkeys(k for a in maps if (k := clean_public_text(a.get("type")))))
    return f"[{len(atts)} {kinds or 'media'} attachment{'s' if len(atts) != 1 else ''}]"


def _extract_embed_html_summary(raw_html: object) -> tuple[str | None, int | None]:
    if not isinstance(raw_html, str) or not raw_html.strip():
        return None, None
    chunks, skip = _EMBED_TAG_RE.split(raw_html), ""
    out = [chunks[0]]
    for i in range(1, len(chunks), 3):
        tag = chunks[i + 1].lower()
        skip = tag if not skip and not chunks[i] else ("" if chunks[i] and skip == tag else skip)
        if not skip:
            out.append(chunks[i + 2])
    nbytes = len(raw_html.encode("utf-8"))
    txt = clean_public_text(" ".join(out), max_chars=2_000)
    return txt or f"Embed HTML ({nbytes} bytes).", nbytes


def unwrap_twitter_fields(src: Mapping[str, Any], dst: dict[str, Any], author_key: str) -> None:
    if leg := _map(src, "legacy"):
        dst.update(leg)
    if note := _nested_str(src, _TEXT_PATHS[0]):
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


def _opaque_token(m: Mapping[str, Any], k: str) -> str | None:
    raw: object = m.get(k)
    if isinstance(raw, int) and not isinstance(raw, bool):
        return str(raw)
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s or len(s) > 1_024 or _BAD_TOK_RE.search(s):
        return None
    if s.isdigit():
        return s
    return None if _sup._contains_sensitive_metadata_string(s, key=k) else s


def _comment_stats(
    src: Mapping[str, Any], item: Mapping[str, Any], replies: list[Any] | None
) -> dict[str, Any]:
    eng = _map(src, "engagement") or {}
    m = {**eng, **{k: v for k, v in src.items() if isinstance(v, (int, str))}}
    rc = _first_int(m, *_K["cr"], "replies")
    vals = [x for x in (rc, len(replies) if replies is not None else None) if x is not None]
    out: dict[str, Any] = {
        "score": _first_int(m, *_K["cs"]),
        "reply_count": max(vals) if vals else None,
    }
    if out["score"] is None:
        out["score"] = _react_total(src.get("reactCounts"))
    out |= {k: v for k in _OPT_TOK[:3] if (v := _opaque_token(item, k)) is not None}
    more = _dig(item, ("replies", "more"))
    cur = _opaque_token(more, "cursor") if isinstance(more, Mapping) else None
    if isinstance(more, Mapping) and not _sup._is_terminal_page(more) and cur and cur != "null":
        out["reply_cursor"] = cur
    return out


def _comment_summary(item: Mapping[str, Any]) -> dict[str, Any] | None:
    src = item["post"] if isinstance(item.get("post"), Mapping) else item
    text = _extract_nested_text(src, max_chars=500) or _first_str(src, *_K["ct"], max_chars=500)
    if not (text := text or _first_str(item, *_K["ct"], max_chars=500)):
        return None
    summary: dict[str, Any] = {
        "id": _first_str(src, "id", "cid", "pk") or _first_str(item, "id", "cid", "pk"),
        "author": _item_author(src) or _first_str(src, "username", "replyPosterDisplayName"),
        "text": text,
        "created_at": _first_str(src, *_K["fd"]) or _extract_unix_ts(src),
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
    used = 2
    if not isinstance(raw_comments, list):
        return summaries, lines
    for entry in raw_comments[:_MAX_MARKDOWN_ITEMS]:
        if not isinstance(entry, Mapping):
            continue
        summary = _comment_summary(entry)
        if summary is None:
            continue
        if len(summaries) < _MAX_METADATA_ITEMS:
            for cand in (summary, {k: v for k, v in summary.items() if k not in _OPT_TOK}):
                sz = len(json.dumps(cand, ensure_ascii=False, separators=(",", ":")).encode()) + 1
                if used + sz <= _MAX_COMMENTS_META_BYTES:
                    summaries.append(cand)
                    used += sz
                    break
        prefix = f"**{summary['author']}**" if "author" in summary else "Comment"
        score_txt = _comment_tag(summary, bool(_comment_replies(entry)))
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

    count = sum(1 for ln in comment_lines if ln.startswith("- "))
    tk = ("comment_count", "num_comments", "total")
    total = _first_int(payload, *tk) or (_first_int(post, *tk) if post is not None else None)
    distinct_total = total if total is not None and total > count else None
    facts = [
        ("Subreddit", _first_str(post, "subreddit") if post else None),
        ("Author", _item_author(post) if post else None),
        ("Comments Returned", count),
        ("Total Comments", distinct_total),
    ]
    content = _render_sections(title, facts, blocks, title)
    meta: dict[str, Any] = {
        "comment_count": count,
        "total_comments": distinct_total,
        "post_id": _first_str(post, "id") if post else _first_str(payload, "post_id"),
        "feedback_id": _opaque_token(payload, "feedback_id"),
        "subreddit": _first_str(post, "subreddit") if post else None,
        "comments": summaries or None,
    }
    return title, content, meta


_PROFILE_SUBPATHS: Final[dict[str, tuple[tuple[str, ...], ...]]] = {
    "apple_music": (("data",),),
    "github": (("contributions",),),
    "instagram": (("data", "user"),),
    "kwai": (("data",),),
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
    payload: Mapping[str, Any], descriptor: _Route, *, requested_url: str | None = None
) -> RenderedDocument:
    """Render profiles, channels, companies, groups, communities, and artists."""
    src = _unwrap_profile(payload, descriptor.platform)
    ex = _profile_extra(src, descriptor, requested_url)
    handle = _first_str(src, "handle", "username", "screen_name", "uniqueId", "login", "acct")
    handle = handle or _first_str(src, "kwai_id") or ex.get("handle")
    handle = handle.lstrip("@") or None if handle else None
    title = _cap_title(
        _first_str(
            src,
            "name",
            "displayName",
            "display_name",
            "full_name",
            "nickname",
            "user_name",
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
        *_sig(descriptor.platform),
        "headline",
        "note",
    )
    bio = bio or ex.get("body")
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
        "track_count",
    )
    if posts_count is None and isinstance(edge := src.get("edge_owner_to_timeline_media"), Mapping):
        posts_count = _first_int(edge, "count")
    embed_src = src.get("html") if descriptor.resource == "embed" or bio is None else None
    embed_summary, embed_bytes = _extract_embed_html_summary(embed_src)
    likes = _first_int(src, "likeCount", "like_count", "heart", "heartCount")
    likes = likes if likes is not None else _first_int(src, "likes_count")
    verified = _first_bool(src, "isVerified", "is_verified", "verified", "is_blue_verified")
    category = _first_str(src, "category", "industry", "type")
    location = _first_str(src, "headquarters", "location", "country")
    region = _first_str(src, "region")
    website = safe_public_http_url(src.get("website") or src.get("external_url") or src.get("blog"))
    website = website or safe_public_http_url(src.get("websiteUrl"))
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
        *ex.get("facts", ()),
    ]
    blocks: list[str] = []
    if bio:
        blocks.append(bio)
    elif embed_summary:
        blocks.append(embed_summary)
    blocks.extend(ex.get("blocks", ()))
    if links:
        blocks.append("## Public Links\n\n" + "\n".join(f"- {u}" for u in links[:10]))
    if isinstance(lb := src.get("lastBroadcast"), Mapping) and (
        lb_title := _first_str(lb, "title")
    ):
        blocks.append(f"## Last Broadcast\n\n{lb_title}")
    content = _render_sections(title, facts, blocks, title)
    meta: dict[str, Any] = {
        "id": _first_id(src, "rest_id", "id", "channelId", "pk", "subreddit_id"),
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
        **ex.get("meta", {}),
    }
    return title, content, meta


def render_link_in_bio(
    payload: Mapping[str, Any], descriptor: ScrapeCreatorsRouteDescriptor
) -> RenderedDocument:
    """Render Linktree/Komi/Pillar/Linkbio/Linkme pages with sanitized public links."""
    if descriptor.platform == "linkme" and isinstance(p := payload.get("profile"), Mapping):
        payload = {**payload, **p}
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
    if isinstance(web := payload.get("webLinks"), list):
        raw_links = list(raw_links)
        for g in (x for x in web if isinstance(x, Mapping)):
            raw_links.extend(sub if isinstance(sub := g.get("links"), list) else (g,))
    rendered_links: list[dict[str, Any]] = []
    md_links: list[str] = []
    for item in raw_links[:_MAX_MARKDOWN_ITEMS]:
        if not isinstance(item, Mapping):
            continue
        url = safe_public_http_url(item.get("url") or item.get("href"))
        url = url or safe_public_http_url(item.get("linkValue"))
        if url is None:
            continue
        label = _first_str(item, "title", "faceValue", "label", "name") or url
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
    "apple_music": (("data",),),
    "bluesky": (("post",), ("post", "record")),
    "github": (("repository",),),
    "instagram": (("data", "xdt_shortcode_media"),),
    "kick": (("video",), ("clip",), ("livestream",)),
    "kwai": (("data",),),
    "snapchat": (("spotlight",),),
    "threads": (("post",),),
    "tiktok": (("aweme_detail",), ("aweme_detail", "statistics")),
    "twitch": (("data", "clip"), ("clip",)),
    "twitter": (("legacy",),),
}


def _unwrap_tiktok_item(payload: Mapping[str, Any], dst: dict[str, Any]) -> None:
    if music := _map(payload, "music_info"):
        dst.update(music)
        dst["id"] = _first_str(music, "id_str") or dst.get("id")
        if not dst.get("author"):
            dst.setdefault("author_name", _first_str(music, "owner_nickname", "owner_handle"))
    if pinfo := _map(payload, "product_info"):
        dst.update({**pinfo, **(_map(pinfo, "product_base") or {})})
        if shop := _map(pinfo, "shop_info") or _map(payload, "shop_info"):
            dst.setdefault("author_name", _first_str(shop, "name", "shop_name"))
    if uinfo := _map(payload, "liveRoomUserInfo"):
        dst.setdefault("author", _map(uinfo, "user") or uinfo)
        dst.update(_map(uinfo, "liveRoom") or {})
    if room := _map(payload, "liveRoom"):
        dst.update(room)
        if rs := _map(room, "liveRoomStats"):
            dst.setdefault("view_count", _first_int(rs, "userCount", "viewer_count"))


def _unwrap_instagram_item(dst: dict[str, Any]) -> None:
    edges = _dig(dst, ("edge_media_to_caption", "edges"))
    e0 = edges[0] if isinstance(edges, list) and edges and isinstance(edges[0], Mapping) else None
    if e0 and dst.get("caption") is None:
        dst["caption"] = _nested_str(e0, ("node", "text"))
    if dst.get("play_count") is None:
        dst["play_count"] = _first_int(dst, "video_play_count")
    ig = (("like_count", "edge_media_preview_like"), ("comment_count", "edge_media_to_comment"))
    for k, ek in (*ig, ("comment_count", "edge_media_to_parent_comment")):
        if dst.get(k) is None and (em := _map(dst, ek)):
            dst[k] = _first_int(em, "count")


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
            merged[k] = _first_int(tpai, tk) if merged.get(k) is None else merged[k]
    return merged


def _item_author(src: Mapping[str, Any]) -> str | None:
    if direct := _first_str(src, "author_name", "pageName", "uploader", "reviewer_name"):
        return direct
    for key in _K["ak"]:
        val = src.get(key)
        if isinstance(val, list) and val:
            val = val[0]
        if isinstance(val, str) and (txt := clean_public_text(val)):
            return txt
        if isinstance(val, Mapping):
            name = _first_str(val, *_K["au"])
            if name:
                return name
            for path in (("profile", "name"), ("personCreator", "name")):
                if an := _nested_str(val, path):
                    return an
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
        amt = _first_str(raw, *_K["pr"])
        cur = _first_str(raw, "currency")
        if amt and cur and cur not in amt:
            return f"{cur} {amt}"
        return amt
    return None


def _sponsor_url(e: Mapping[str, Any]) -> str | None:
    raw = e.get("url") or e.get("website") or e.get("link")
    if isinstance(raw, str) and re.fullmatch(r"[^:/\s.]+\.[^:/\s]+(?:/\S*)?", s := raw.strip()):
        raw = f"https://{s}"
    return safe_public_http_url(raw)


def _sponsor_row(e: Any) -> tuple[Any, str] | None:
    if isinstance(e, str):
        return (n, f"- {n}") if (n := clean_public_text(e, max_chars=200)) else None
    if not isinstance(e, Mapping):
        return None
    n = _first_str(e, "name", "sponsor", "brand", "title", "domain", max_chars=200)
    r = _first_str(e, "reason", "description", "summary", "confidence", max_chars=300)
    u = _sponsor_url(e)
    if not (row := {k: v for k, v in (("name", n), ("url", u), ("reason", r)) if v}):
        return None
    head = f"{n} ({u})" if n and u else (n or u or "Sponsor")
    return row, f"- {head}{f' — {r}' if r else ''}"


def _render_youtube_sponsors(payload: Mapping[str, Any]) -> RenderedDocument:
    src = {**(_map(payload, "video") or {}), **payload}
    det = _map(payload, "sponsorDetection") or {}
    vid = _first_str(src, "videoId", "video_id", "id")
    title = _first_str(src, "title", max_chars=200) or "YouTube Sponsors"
    raw = payload.get("suspectedSponsors") or det.get("sponsors")
    rows = [r for e in (raw[:20] if isinstance(raw, list) else ()) if (r := _sponsor_row(e))]
    sponsors, lines = map(list, zip(*rows, strict=False)) if rows else ([], [])
    has_sp = _first_bool(det, "hasSponsor", "has_sponsor", "detected")
    if has_sp is None and (sponsors or det or "suspectedSponsors" in payload):
        has_sp = bool(sponsors)
    summary = _first_str(det, "summary", "reason", "explanation", max_chars=500)
    summary = summary or clean_public_text(payload.get("sponsorDetection"), max_chars=500)
    facts = [("Video ID", vid), ("Sponsor Detected", has_sp), ("Suspected Sponsors", len(sponsors))]
    body = "## Suspected Sponsors\n\n" + "\n".join(lines) if lines else "No sponsors detected."
    meta: dict[str, Any] = {"video_id": vid, "has_sponsor": has_sp, "sponsor_count": len(sponsors)}
    meta |= {"suspected_sponsors": sponsors or None, "sponsor_detection_summary": summary}
    return title, _render_sections(title, facts, list(filter(None, (summary, body))), title), meta


def render_item(
    payload: Mapping[str, Any], descriptor: ScrapeCreatorsRouteDescriptor
) -> RenderedDocument:
    """Render a single post, video, pin, ad, job, listing, event, track, or repository."""
    if descriptor.route_id == "youtube.sponsors":
        return _render_youtube_sponsors(payload)
    src = _unwrap_item(payload, descriptor.platform)
    ex = _item_extra(src, descriptor)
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
        "message",
        *_sig(descriptor.platform),
    )
    body = _extract_nested_text(src) or body or _extract_media_fallback(src)
    body = body or ex.get("body")
    title = _first_str(src, "title", "name", "headline", "full_name", max_chars=200)
    title = title or _first_str(src, "session_title", "llmTitle", max_chars=200)
    if title is None and body:
        ls = body.splitlines()
        title = ls[0].strip()[:120].rstrip()
        if ls[0].strip() == title:
            body = "\n".join(ls[1:]).strip() or None
    if title is None:
        title = _default_title(descriptor)
    views = _first_int(src, "viewCountInt", "view_count", "play_count", "playcount", "views")
    if views is None:
        views = _first_int(src, "viewCount", "viewer_count", "viewers", "playback_count")
    likes = _first_int(
        src,
        "likeCountInt",
        "like_count",
        "likeCount",
        *_K["il"],
        "favorite_count",
        "score",
        "stargazers_count",
    )
    comments = _first_int(src, *_K["c"])
    shares = _first_int(src, *_K["sh"])
    published = _first_str(
        src,
        "created_at_iso",
        "created_at",
        "createdAt",
        "create_time_utc",
        "publishedAt",
        "datePublished",
        "publishDate",
        "release_date",
        "releaseDate",
        "date_posted",
        "startDateString",
        "day_time_sentence",
        "listing_date_text",
    ) or _extract_unix_ts(src)
    price = _item_price(src)
    ad_active = _first_bool(src, "isActive", "is_active")
    is_live = _first_bool(src, "is_live", "isLive")
    inline_tr, _, _ = _extract_transcript_body(payload)

    item_id = _first_id(
        src,
        "rest_id",
        "entityId",
        "id",
        "post_id",
        "aweme_id",
        "adArchiveID",
        "creativeId",
        "shortcode",
        *_K["ii"],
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
        *ex.get("facts", ()),
    ]
    blocks: list[str] = []
    if body and body != title:
        blocks.append(body)
    blocks.extend(ex.get("blocks", ()))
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
        **ex.get("meta", {}),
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
    *_K["cl"],
    "refinements",
    "data",
)


def _unwrap_feed_entry(item: Mapping[str, Any]) -> dict[str, Any]:
    sub = _map(item, "media") or _map(item, "post")
    parent_url = any(item.get(k) for k in ("permalink", "html_url", "event_url"))
    if sub and sub is item.get("media") and parent_url:
        sub = {k: v for k, v in sub.items() if k != "url"}
    base = {**sub, **{k: v for k, v in item.items() if v is not None}} if sub else item
    dst = {**(_map(base, "record") or {}), **base}
    unwrap_twitter_fields(base, dst, "author_name")
    if stats := _map(base, "statistics"):
        for k in ("digg_count", "play_count", "comment_count", "share_count"):
            dst.setdefault(k, _first_int(stats, k))
    return dst


def _bsky_post_url(src: Mapping[str, Any]) -> str | None:
    uri = src.get("uri")
    if not isinstance(uri, str) or "/app.bsky.feed.post/" not in uri:
        return None
    handle, rkey = _nested_str(src, ("author", "handle")), uri.rsplit("/", 1)[-1].strip()
    if (
        handle
        and ".." not in handle
        and _SAFE_BSKY_HANDLE_RE.fullmatch(handle)
        and _SAFE_CODE_RE.fullmatch(rkey)
    ):
        return safe_public_http_url(f"https://bsky.app/profile/{handle}/post/{rkey}")
    return None


def _feed_item_url(src: Mapping[str, Any], desc: ScrapeCreatorsRouteDescriptor) -> str | None:
    for k in ("url", "permalink_url", "playlistUrl", "event_url", "permalink", "html_url"):
        if (u := safe_public_http_url(src.get(k))) is not None:
            return u
    code = _first_str(src, "code", "shortcode") if desc.platform == "instagram" else None
    if code and _SAFE_CODE_RE.fullmatch(code):
        is_r = desc.resource in {"reels", "audio_reels", "trending"} or src.get("media_type") == 2
        kind = "reel" if is_r or src.get("product_type") == "clips" else "p"
        return safe_public_http_url(f"https://www.instagram.com/{kind}/{code}/")
    return _bsky_post_url(src) if desc.platform == "bluesky" else None


def _collection_item_summary(item: Mapping[str, Any], desc: _Route) -> dict[str, Any] | None:
    item = _unwrap_feed_entry(item)
    title = _first_str(item, *_K["ft"], max_chars=200)
    text = _extract_nested_text(item, max_chars=500) or _first_str(
        item, *_K["fx"], *_sig(desc.platform), max_chars=500
    )
    text = text or _extract_media_fallback(item)
    text = _flat(text, 300) if text else None
    url = _feed_item_url(item, desc)
    if title is None and text is None and url is None:
        return _enrich_item(item, None, desc)
    summary: dict[str, Any] = {
        "id": _first_id(item, *_K["fi"]),
        "title": title,
        "text": text if text != title else None,
        "url": url,
        "author": _item_author(item),
        "published_at": _first_str(item, *_K["fd"]) or _extract_unix_ts(item),
        "score": _first_int(item, *_K["fs"]),
        "video_count": _first_int(item, "videoCount", "video_count"),
        "rating": _first_num(item, "review_rating", "rating"),
        "comments": _first_int(item, *_K["c"]),
        "shares": _first_int(item, *_K["sh"]),
    }
    return _enrich_item(item, {k: v for k, v in summary.items() if v is not None}, desc)


def _first_collection_list(payload: Mapping[str, Any]) -> list[Any]:
    for key in _COLLECTION_KEYS:
        cand = payload.get(key)
        if isinstance(cand, list) and cand:
            return cand
    return _first_collection_list(d) if isinstance(d := payload.get("data"), Mapping) else []


def _collect_item_summaries(raw_items: Sequence[Any], desc: _Route) -> tuple[list[Any], list[str]]:
    summaries: list[dict[str, Any]] = []
    lines: list[str] = []
    for entry in raw_items[:_MAX_MARKDOWN_ITEMS]:
        if not isinstance(entry, Mapping):
            continue
        summary = _collection_item_summary(entry, desc)
        if summary is None:
            continue
        if len(summaries) < _MAX_METADATA_ITEMS:
            summaries.append(summary)
        label = summary.get("title") or summary.get("text") or summary.get("url") or "Item"
        who = "" if summary.get("title") else summary.get("author") or ""
        prefix = f"**{who}**: " if who and summary.get("text") else ""
        suffix = f" — {summary['text']}" if summary.get("title") and summary.get("text") else ""
        s = summary
        ex = [str(lg)] if (lg := s.get("language")) else []
        if s.get("forks") is not None or lg:
            ex += [f"{s['score']} stars"] if s.get("score") is not None else []
            ex += [f"{s['forks']} forks"] if s.get("forks") is not None else []
        ex += [f"{s['plays']:,} plays"] if s.get("plays") is not None else []
        ex += [str(s["published_at"])] if s.get("published_at") else []
        ex += [f"[link]({s['url']})"] if s.get("url") and s["url"] != label else []
        lines.append(f"- {prefix}{label}{suffix}{f' ({" · ".join(ex)})' if ex else ''}")
    return summaries, lines


def render_collection(
    payload: Mapping[str, Any], descriptor: ScrapeCreatorsRouteDescriptor
) -> RenderedDocument:
    """Render feeds, subreddits, events, playlists, shops, repositories, and trending lists."""
    groups, ex_meta, ex_facts, ex_title = _col_extra(payload, descriptor)
    title = _cap_title(
        _first_str(payload, "title", "name", "display_name", max_chars=_MAX_TITLE_CHARS)
        or ex_title
        or _default_title(descriptor)
    )
    desc = _first_str(payload, "description", "bio")
    groups = groups or ([("Items", r)] if (r := _first_collection_list(payload)) else [])
    summaries: list[dict[str, Any]] = []
    blocks: list[str] = [desc] if desc else []
    for hd, items in groups:
        ss, sl = _collect_item_summaries(items, descriptor)
        summaries.extend(ss[: max(0, _MAX_METADATA_ITEMS - len(summaries))])
        if sl:
            blocks.append(f"## {hd}\n\n" + "\n".join(sl))
    blocks = blocks or ["No items returned."]
    total = sum(len(it) for _, it in groups)
    is_top = _first_bool(payload, "isTopCreator")
    facts = [("Item Count", total), ("Top Creator", is_top), *ex_facts]
    content = _render_sections(title, facts, blocks, title)
    meta: dict[str, Any] = {
        "item_count": total,
        "is_top_creator": is_top,
        "items": summaries or None,
        **ex_meta,
    }
    return title, content, meta


def _nz(d: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if v is not None and v != [] and v != {}}


def _ex(f: Any = (), b: Any = (), m: dict[str, Any] | None = None, **kw: Any) -> dict[str, Any]:
    return {"facts": f, "blocks": [x for x in b if x], "meta": _nz(m or {}), **kw}


def _named(e: _M, *keys: str) -> str | None:
    for k in keys:
        v = v[0] if isinstance(v := e.get(k), list) and v else e.get(k)
        t = _first_str(v, "name", "title") if isinstance(v, Mapping) else clean_public_text(v)
        if t:
            return t
    return None


def _flat(text: str, n: int = 300) -> str:
    return f"{s[: n - 1].rstrip()}…" if len(s := " ".join(text.split())) > n else s


def _react_total(raw: object) -> int | None:
    if isinstance(raw, list):
        vs = [_first_int(e, "reactCount", "count") for e in raw if isinstance(e, Mapping)]
        return sum(ns) if (ns := [v for v in vs if v is not None]) else None
    if isinstance(raw, Mapping):
        vs = [v for v in raw.values() if isinstance(v, int) and not isinstance(v, bool)]
        return t if (t := _first_int(raw, "total")) is not None else (sum(vs) if vs else None)
    return raw if isinstance(raw, int) and not isinstance(raw, bool) else None


def _comment_tag(s: _M, has_rep: bool) -> str:
    t = [f"{s['score']} pts"] if "score" in s else []
    t += [f"{s['reply_count']} replies"] if not has_rep and s.get("reply_count") else []
    t += [str(s["created_at"])] if s.get("created_at") else []
    return f" ({' · '.join(t)})" if t else ""


def _date_part(m: _M, *ks: str) -> str | None:
    return _first_str(m, *ks) or (str(v) if (v := _first_int(m, *ks)) is not None else None)


def _sec(raw: object, hd: str, mode: str = "date") -> tuple[str | None, list[Any]]:
    seq = [e for e in (raw[:10] if isinstance(raw, list) else ()) if isinstance(e, Mapping)]
    ps: list[tuple[str, Any]] = []
    for e in seq:
        if mode in {"exp", "edu"}:
            edu = mode == "edu"
            a = _named(e, *_K["sk"]) if edu else _first_str(e, "title", "role", "position")
            b = _first_str(e, *_K["dk"]) if edu else _named(e, *_K["ck"])
            k1, k2, sep = ("school", "degree", " — ") if edu else ("role", "company", " at ")
            if head := f"{a}{sep}{b}" if a and b else (a or b):
                dm = {**(_map(e, "member") or {}), **e}
                st = _date_part(dm, "startDate", "start_date")
                en = _date_part(dm, "endDate", "end_date")
                dt = _first_str(dm, "dates", "dateRange", "duration", "period")
                dt = dt or (f"{st} - {en}" if st and en else (st or en))
                ps.append((f"- {head}{f' ({dt})' if dt else ''}", _nz({k1: a, k2: b, "dates": dt})))
        elif r := _link_row(e, mode):
            ps.append(r)
    return (f"## {hd}\n\n" + "\n".join(a for a, _ in ps), [b for _, b in ps]) if ps else (None, [])


def _link_row(e: _M, mode: str = "date") -> tuple[str, Any] | None:
    t = tr if mode == "plays" and isinstance(tr := e.get("track"), Mapping) else e
    raw = _first_str(t, *_K["au" if mode == "name" else "lp"], max_chars=260)
    lbl = _flat(raw, 220) if raw else None
    if mode == "name":
        rl = _first_str(t, "headline", "title") if lbl else None
        txt = f"{lbl} ({rl})" if rl and rl != lbl else lbl
        return (f"- {txt}", txt) if txt else None
    url = None if mode == "plays" else safe_public_http_url(t.get("url") or t.get("link"))
    if not (lbl or url):
        return None
    ms = _first_int(t, "duration_ms") if mode == "dur" else None
    pl = _first_int(t, "playcount", "play_count") if mode == "plays" else None
    dt = _first_str(t, *_K["fd"]) if mode == "date" else None
    tag = f"{pl:,} plays" if pl is not None else (_sup.format_duration_ms(ms) or dt)
    body = f"[{lbl}]({url})" if lbl and url else (lbl or url)
    nk, rid = ("name", _first_str(t, "id")) if mode == "plays" else ("title", None)
    row = {nk: lbl, "id": rid, "url": url, "published_at": dt, "duration_ms": ms, "playcount": pl}
    return f"- {body}{f' ({tag})' if tag else ''}", _nz(row)


def _li_company(src: _M) -> _D:
    ec, sz = _first_int(src, "employeeCount", "employee_count"), _first_str(src, "size")
    ct, sl = _first_str(src, "type"), _first_str(src, "slogan")
    fv = src.get("founded")
    fnd = _date_part(fv, "year") if isinstance(fv, Mapping) else _date_part(src, "founded")
    f: list[Any] = [("Employees", ec), ("Size", sz), ("Founded", fnd), ("Type", ct), ("Slogan", sl)]
    m: _D = dict(employee_count=ec, company_size=sz, founded=fnd, company_type=ct, slogan=sl)
    blks: list[str | None] = []
    for k, hd, lb, mk, md in (
        ("posts", "Recent Posts", "Posts Listed", "recent_posts", "date"),
        ("employees", "Notable Employees", "Employees Listed", "employees", "name"),
        ("similarPages", "Similar Pages", "Similar Pages", "similar_pages", "name"),
    ):
        if isinstance(v := src.get(k), list) and v:
            blk, rows = _sec(v, hd, md)
            blks.append(blk)
            f.append((lb, len(v)))
            m |= {f"{mk}_count": len(v), mk: rows}
    return _ex(f, blks, m)


def _gh_contrib(src: _M) -> _D:
    rd = src.get("days") if isinstance(src.get("days"), list) else src.get("contributions")
    ok = [d for d in (rd if isinstance(rd, list) else ()) if isinstance(d, Mapping)]
    ck = ("contribution_count", "count", "contributionCount")
    cs = [c for d in ok if (c := _first_int(d, *ck)) is not None]
    tot = _first_int(src, "total_contributions", "totalContributions", "total")
    tot = sum(cs) if tot is None and cs else tot
    act = sum(1 for c in cs if c > 0) if cs else None
    act_s = f"{act} / {len(cs)}" if act is not None else None
    ts = f"{tot} total contributions" if tot is not None else None
    blk = " — ".join(filter(None, (ts, f"{act_s} active days" if act_s else None)))
    m = dict(total_contributions=tot, active_days=act, days_tracked=len(cs) or None)
    return _ex([("Total Contributions", tot), ("Active Days", act_s)], (blk,), m)


def _am_extra(src: _M, rid: str = "apple_music.artist") -> _D:
    r = src.get("editorial_notes") or src.get("editorialNotes")
    ed = _first_str(r, "standard", "short") if isinstance(r, Mapping) else clean_public_text(r)
    if rid == "apple_music.artist":
        sm, sg = _sec(src.get("top_songs"), "Top Songs", "dur")
        am, al = _sec(src.get("albums"), "Albums", "dur")
        return _ex((), (sm, am), dict(top_songs=sg, albums=al), body=ed)
    dur, alb = _first_int(src, "duration_ms"), _first_str(src, "album_name", "album")
    ds, (tm, tk) = _sup.format_duration_ms(dur), _sec(src.get("tracks"), "Tracks", "dur")
    m = dict(album=alb, duration_ms=dur, tracks=tk)
    return _ex([("Album", alb), ("Duration", ds)], (tm,), m, body=ed)


def _sp_items(raw: object) -> list[_M]:
    seq = raw.get("items") if isinstance(raw, Mapping) else raw
    return [e for e in (seq if isinstance(seq, list) else ()) if isinstance(e, Mapping)]


def _sp_album_date(e: _M) -> str | None:
    if not isinstance(dt := e.get("date"), Mapping):
        return _first_str(e, "date", "release_date", "releaseDate")
    if (y := _first_int(dt, "year")) is None or not (1 <= y <= 9999):
        return _first_str(dt, "isoString")
    m, d = _first_int(dt, "month"), _first_int(dt, "day")
    if m is not None and 1 <= m <= 12:
        return f"{y:04d}-{m:02d}-{d:02d}" if d is not None and 1 <= d <= 31 else f"{y:04d}-{m:02d}"
    return str(y)


def _sp_album_url(e: _M) -> str | None:
    if u := safe_public_http_url(_dig(e, ("sharingInfo", "shareUrl"))) or safe_public_http_url(
        e.get("url")
    ):
        return u
    parts = (_first_str(e, "uri") or "").split(":")
    if len(parts) >= 3 and parts[0] == "spotify" and parts[1] == "album" and parts[2]:
        return safe_public_http_url(f"https://open.spotify.com/album/{quote(parts[2], safe='')}")
    return None


def _sp_track_count(e: _M) -> int | None:
    tm = _map(e, "tracks")
    tc = _first_int(tm, "totalCount", "total") if tm else None
    if tc is None:
        tc = _first_int(e, "total_tracks", "track_count")
    return tc if tc is not None and tc >= 0 else None


def _sp_album_row(e: _M) -> tuple[str, _D] | None:
    raw_name, url = _first_str(e, "name", "title", max_chars=200), _sp_album_url(e)
    name = _flat(raw_name, 200) if raw_name else None
    if not (name or url):
        return None
    dt, tc = _sp_album_date(e), _sp_track_count(e)
    parts = [dt] if dt else []
    if tc is not None:
        parts.append(f"{tc} track" if tc == 1 else f"{tc} tracks")
    head = f"[{name}]({url})" if name and url else (name or str(url))
    tag = f" ({' · '.join(parts)})" if parts else ""
    row = _nz(
        {"id": _first_id(e, "id"), "name": name, "release_date": dt, "track_count": tc, "url": url}
    )
    return f"- {head}{tag}", row


def _sp_artist(src: _M) -> _D:
    bio, st = _nested_str(src, ("biography", "text")), _map(src, "stats")
    ml = _first_int(st, "monthlyListeners", "monthly_listeners") if st else None
    rt = _sp_items(_dig(src, ("discography", "topTracks"))) or _sp_items(src.get("topTracks"))
    tm, trk = _sec(rt, "Top Tracks", "plays")
    ra = (
        _sp_items(_dig(src, ("discography", "albums")))
        or _sp_items(_dig(src, ("discography", "popularReleasesAlbums")))
        or _sp_items(src.get("albums"))
    )
    ap = [r for e in ra[:_MAX_METADATA_ITEMS] if (r := _sp_album_row(e))]
    am = "## Albums\n\n" + "\n".join(ln for ln, _ in ap) if ap else None
    m = dict(monthly_listeners=ml, top_tracks=trk, albums=[row for _, row in ap])
    return _ex([("Monthly Listeners", ml)], (tm, am), m, body=bio)


def _li_url_handle(url: str | None) -> str | None:
    segs = [s for s in urlsplit(url).path.split("/") if s] if url else []
    if len(segs) < 2 or segs[0].lower() != "in":
        return None
    raw = unquote(segs[1]).lstrip("@").strip()
    return None if not raw or _BAD_TOK_RE.search(raw) else clean_public_text(raw)


def _profile_extra(src: _M, desc: _Route, url: str | None) -> _D:
    rid = desc.route_id
    if rid == "linkedin.profile":
        em, exp = _sec(src.get("experience"), "Experience", "exp")
        dm, edu = _sec(src.get("education"), "Education", "edu")
        pm, pst = _sec(src.get("recentPosts"), "Recent Posts", "date")
        am, art = _sec(src.get("articles"), "Articles", "date")
        m = dict(experience=exp, education=edu, recent_posts=pst, articles=art)
        return _ex((), (em, dm, pm, am), m, handle=_li_url_handle(url))
    if rid == "reddit.profile":
        tk, cr = _first_int(src, "total_karma"), _extract_unix_ts(src)
        return _ex([("Total Karma", tk), ("Created", cr)], m=dict(total_karma=tk, created_at=cr))
    d = {
        "linkedin.company": _li_company,
        "github.contributions": _gh_contrib,
        "spotify.artist": _sp_artist,
    }
    return _am_extra(src) if rid == "apple_music.artist" else (f(src) if (f := d.get(rid)) else {})


def _item_extra(src: _M, desc: _Route) -> _D:
    rid = desc.route_id
    if rid == "kick.live":
        live, cat = _first_bool(src, "is_live"), _named(src, "category", "categories")
        st = "Live" if live is True else ("Offline" if live is False else None)
        off = f"{_named(src, 'channel', 'channel_slug') or 'Channel'} is currently offline."
        f = [("Status", st), ("Category", cat)]
        return _ex(f, m=dict(status=st, category=cat), body=off if live is False else None)
    if rid == "pinterest.pin":
        agg, imgs = _dig(src, ("aggregatedPinData", "aggregatedStats")), src.get("images")
        orig = src.get("imageSpec_orig")
        has_i = (isinstance(orig, Mapping) and bool(orig)) or (
            isinstance(imgs, Mapping) and bool(imgs)
        )
        ic = len(imgs) if isinstance(imgs, list) and imgs else (1 if has_i else None)
        sv = _first_int(agg, "saves") if isinstance(agg, Mapping) else None
        bd, lk = _named(src, "board"), safe_public_http_url(src.get("link"))
        f = [("Saves", sv), ("Board", bd), ("Outbound Link", lk), ("Images", ic)]
        return _ex(f, m=dict(saves=sv, board=bd, link=lk, image_count=ic))
    if rid == "github.repository":
        fk, lg = _first_int(src, "forks_count", "forks"), _first_str(src, "language")
        return _ex([("Forks", fk), ("Language", lg)], m=dict(forks=fk, language=lg))
    return _am_extra(src, rid) if rid in {"apple_music.album", "apple_music.track"} else {}


def _tw_seg(seg: _M) -> _D:
    s, e = _first_str(seg, "startAt"), _first_str(seg, "endAt")
    cat, can = _named(seg, "category", "categories"), seg.get("isCancelled") is True
    win = f"{s} - {e}" if s and e else (s or e or "Scheduled stream")
    t_s = f": {t}" if (t := _first_str(seg, "title", max_chars=120)) else ""
    lbl = f"{'[Cancelled] ' if can else ''}{win}{t_s}{f' [{cat}]' if cat else ''}"
    d: _D = {"id": _first_str(seg, "id"), "title": lbl, "published_at": s, "category": cat}
    return _nz(d | ({"is_cancelled": True} if can else {}))


def _col_extra(p: _M, desc: _Route) -> tuple[list[Any], _D, list[Any], str | None]:
    rid = desc.route_id
    if rid == "twitch.schedule":
        p1 = _dig(p, ("channel", "schedule", "segments")) or _dig(p, ("schedule", "segments"))
        raw = p1 or _dig(p, ("data", "channel", "schedule", "segments")) or p.get("segments")
        segs = [_tw_seg(e) for e in raw if isinstance(e, Mapping)] if isinstance(raw, list) else []
        ch = _nested_str(p, ("channel", "displayName")) or _nested_str(p, ("channel", "login"))
        return ([("Items", segs)] if segs else []), {}, [], (f"{ch} Schedule" if ch else None)
    if rid == "amazon.shop":
        ks = ("videos", "lists", "curations", "trendingPicks")
        vs = [(k, v) for k in ks if isinstance(v := p.get(k), list) and v]
        return [(k.replace("P", " P").title(), v) for k, v in vs], {}, [], None
    if rid == "pinterest.topic":
        sc = _first_int(p, "search_count", "searchCount")
        sc = sc if sc is not None else _first_str(p, "search_count", "searchCount")
        rr = raw_r if isinstance(raw_r := p.get("refinements"), list) else []
        refs = [{"title": e} if isinstance(e, str) else e for e in rr]
        ps = (("Pins", p.get("pins")), ("Refinements", refs))
        grps = [(h, v) for h, v in ps if isinstance(v, list) and v]
        fs = [("Search Count", sc)] if sc is not None else []
        return grps, _nz({"search_count": sc}), fs, None
    return [], {}, [], None


def _gh_act(raw: _M, summary: _D | None) -> _D | None:
    ti, pts, dr = _first_str(raw, "summary", "title"), [], raw.get("details")
    gk = (*_K["lp"], "summary", "repository", "repo")
    for e in dr[:5] if isinstance(dr, list) else ():
        if isinstance(e, str) and (t := clean_public_text(e, max_chars=100)):
            pts.append(t)
        elif isinstance(e, Mapping) and (lb := _first_str(e, *gk, max_chars=100)):
            c = _first_int(e, "commits", "count")
            pts.append(f"{lb} ({c})" if c is not None else lb)
    det = _flat("; ".join(pts), 260) if pts else None
    return _nz({"title": ti, "text": det, **(summary or {})}) if ti or det else summary


def _enrich_item(raw: _M, summary: _D | None, desc: _Route) -> _D | None:
    rid = desc.route_id
    if rid == "github.activity":
        return _gh_act(raw, summary)
    if summary is None:
        return None
    if rid == "github.trending_developers":
        u = _first_str(raw, "username", "login")
        if u and summary.get("title") and u.lower() not in str(summary["title"]).lower():
            summary["title"] = f"{summary['title']} (@{u})"
        rp = _map(raw, "popular_repository") or _map(raw, "popularRepository") or _map(raw, "repo")
        if rp and (rn := _first_str(rp, "name")):
            rd = _first_str(rp, "description", max_chars=180)
            summary.setdefault("text", f"{rn}: {rd}" if rd else rn)
    elif rid in {"github.repositories", "github.trending_repositories"}:
        fk = _first_int(raw, "forks_count", "forks")
        summary |= _nz({"forks": fk, "language": _first_str(raw, "language")})
    elif rid == "soundcloud.artist_tracks":
        summary |= _nz({"plays": _first_int(raw, "playback_count")})
    elif rid == "twitch.schedule":
        summary |= _nz({k: raw.get(k) for k in ("published_at", "category", "is_cancelled")})
    return summary
