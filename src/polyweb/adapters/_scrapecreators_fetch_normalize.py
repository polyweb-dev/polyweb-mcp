"""Pure ScrapeCreators Fetch response normalizer.

Projects any ScrapeCreators Fetch JSON response into a deterministic
:class:`FetchedDocument` (Markdown content + bounded, sanitized public metadata)
and safe ``provider_metadata`` (preserving canonical URL, title, ``fetched_at``,
``max_chars`` truncation, and opaque ``next_cursor``). Strips raw billing
fields, private contact data, secrets, and raw diagnostics.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any, Final, cast
from urllib.parse import urlsplit

from polyweb.adapters._scrapecreators_fetch_render import (
    RenderedDocument,
    render_audience,
    render_collection,
    render_comments,
    render_item,
    render_link_in_bio,
    render_profile,
    render_transcript,
)
from polyweb.adapters._scrapecreators_support import (
    ScrapeCreatorsNormalizedFetch,
    ScrapeCreatorsNotFoundError,
    ScrapeCreatorsPayloadError,
    bound_public_metadata,
    canonicalize_public_url,
    safe_public_http_url,
)
from polyweb.models.contracts import FetchedDocument
from polyweb.models.scrapecreators.descriptor import ScrapeCreatorsRouteDescriptor
from polyweb.models.scrapecreators.url_matchers import validate_raw_fetch_url

__all__ = [
    "extract_next_cursor",
    "normalize_scrapecreators_fetch_response",
    "resolve_canonical_fetch_url",
]

_Renderer = Callable[[Mapping[str, Any], ScrapeCreatorsRouteDescriptor], RenderedDocument]

_TRANSCRIPT_RESOURCES: Final[frozenset[str]] = frozenset({"transcript", "ad_transcript"})
_COMMENT_RESOURCES: Final[frozenset[str]] = frozenset({"comments", "comment_replies"})
_PROFILE_RESOURCES: Final[frozenset[str]] = frozenset(
    {
        "artist",
        "basic_profile",
        "channel",
        "community",
        "company",
        "contributions",
        "embed",
        "follower_count",
        "group",
        "podcast",
        "post_count",
        "profile",
        "profile_region",
        "subreddit_details",
    }
)
_COLLECTION_RESOURCES: Final[frozenset[str]] = frozenset(
    {
        "activity",
        "artist_tracks",
        "audio_reels",
        "board",
        "boards",
        "cluster",
        "cluster_posts",
        "clusters",
        "collection_videos",
        "community_posts",
        "company_posts",
        "events",
        "followers",
        "following",
        "group_posts",
        "highlight_detail",
        "highlights",
        "lives",
        "photos",
        "pins",
        "playlist",
        "playlists",
        "podcast_episodes",
        "posts",
        "product_reviews",
        "profile_events",
        "pull_requests",
        "reels",
        "repositories",
        "schedule",
        "shop",
        "shop_products",
        "shorts",
        "showcase",
        "song_videos",
        "subreddit",
        "tagged_posts",
        "topic",
        "trending",
        "trending_developers",
        "trending_repositories",
        "videos",
    }
)
_TERMINAL_FLAGS: Final[tuple[str, ...]] = (
    "has_more",
    "hasMore",
    "has_next_page",
    "more_available",
)
_FALLBACK_CURSOR_KEYS: Final[tuple[str, ...]] = (
    "cursor",
    "continuationToken",
    "after",
    "next_max_id",
    "max_cursor",
    "max_id",
    "pageToken",
    "next_page_id",
    "next_page",
    "min_time",
)


def _select_renderer(resource: str) -> _Renderer:
    if resource in _TRANSCRIPT_RESOURCES:
        return render_transcript
    if resource in _COMMENT_RESOURCES:
        return render_comments
    if resource == "link_in_bio":
        return render_link_in_bio
    if resource == "audience":
        return render_audience
    if resource in _PROFILE_RESOURCES:
        return render_profile
    if resource in _COLLECTION_RESOURCES:
        return render_collection
    return render_item


def _unwrap_payload(payload: Any, descriptor: ScrapeCreatorsRouteDescriptor) -> Mapping[str, Any]:
    if descriptor.route_id == "twitch.clip" and isinstance(payload, list):
        if payload and isinstance(first := payload[0], Mapping):
            data = first.get("data")
            return data if isinstance(data, Mapping) else first
        raise ScrapeCreatorsPayloadError("malformed ScrapeCreators fetch payload")
    if not isinstance(payload, Mapping):
        raise ScrapeCreatorsPayloadError("malformed ScrapeCreators fetch payload")
    return payload


def _check_upstream_errors(
    payload: Mapping[str, Any], descriptor: ScrapeCreatorsRouteDescriptor
) -> None:
    err = payload.get("error")
    err_status = payload.get("errorStatus")
    if isinstance(err, str) and err.strip():
        if err.strip().lower() == "not_found" or err_status == 404:
            raise ScrapeCreatorsNotFoundError("target resource not found")
        raise ScrapeCreatorsPayloadError("ScrapeCreators returned an error response")
    if payload.get("success") is False:
        raise ScrapeCreatorsPayloadError("ScrapeCreators returned an unsuccessful response")
    if (
        descriptor.route_id == "twitter.profile"
        and "userId" in payload
        and payload.get("userId") is None
        and not payload.get("legacy")
        and not payload.get("core")
    ):
        raise ScrapeCreatorsNotFoundError("target profile not found")


def _coerce_cursor(value: object) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return str(value) if value > 0 else None
    if isinstance(value, str):
        text = value.strip()
        return text or None
    return None


def extract_next_cursor(
    payload: Mapping[str, Any],
    descriptor: ScrapeCreatorsRouteDescriptor,
) -> str | None:
    """Extract the opaque continuation cursor when the route supports pagination."""
    if descriptor.cursor is None:
        return None
    if any(payload.get(flag) is False for flag in _TERMINAL_FLAGS):
        return None
    if descriptor.route_id in {"reddit.comments", "reddit.comments.post"}:
        more = payload.get("more")
        if isinstance(more, Mapping):
            if more.get("has_more") is False:
                return None
            if (cur := _coerce_cursor(more.get("cursor"))) is not None:
                return cur
    primary_key = (
        "next_page" if descriptor.cursor.wire_param == "page" else descriptor.cursor.wire_param
    )
    candidate_keys = (
        primary_key,
        *descriptor.cursor.alias_wire_params,
        *_FALLBACK_CURSOR_KEYS,
    )
    seen: set[str] = set()
    for key in candidate_keys:
        if key in seen or key == "page":
            continue
        seen.add(key)
        if (cur := _coerce_cursor(payload.get(key))) is not None:
            return cur
    return None


def _candidate_urls(payload: Mapping[str, Any], platform: str) -> list[str]:
    urls: list[str] = []
    if platform == "reddit":
        raw_post = payload.get("post")
        post: Mapping[str, Any] = raw_post if isinstance(raw_post, Mapping) else payload
        if isinstance(perm := post.get("permalink"), str) and perm.startswith("/"):
            urls.append(f"https://www.reddit.com{perm}")
    for key in ("url", "channel", "permalink_url", "event_url", "share_uri", "permalink"):
        if isinstance(val := payload.get(key), str):
            urls.append(val)
    for outer, inner in (
        ("post", "url"),
        ("repository", "html_url"),
        ("userProfile", "url"),
    ):
        if isinstance(sub := payload.get(outer), Mapping) and isinstance(u := sub.get(inner), str):
            urls.append(u)
    if isinstance(data := payload.get("data"), Mapping):
        for inner_key in ("user", "xdt_shortcode_media"):
            if isinstance(sub := data.get(inner_key), Mapping) and isinstance(
                u := sub.get("url"), str
            ):
                urls.append(u)
    return urls


def _safe_canonical_candidate(raw: str, allowed_hosts: frozenset[str]) -> str | None:
    safe = safe_public_http_url(raw)
    if safe is None:
        return None
    try:
        validate_raw_fetch_url(safe)
        parsed = urlsplit(safe)
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme.lower() != "https"
        or port not in (None, 443)
        or (parsed.hostname or "").lower() not in allowed_hosts
    ):
        return None
    return canonicalize_public_url(safe)


def resolve_canonical_fetch_url(
    payload: Mapping[str, Any],
    descriptor: ScrapeCreatorsRouteDescriptor,
    requested_url: str,
) -> str:
    """Resolve a safe, allowlisted canonical HTTPS URL for ``FetchedDocument.url``."""
    allowed_hosts = frozenset(descriptor.matcher.hosts)
    for raw in _candidate_urls(payload, descriptor.platform):
        if (canonical := _safe_canonical_candidate(raw, allowed_hosts)) is not None:
            return canonical
    return canonicalize_public_url(requested_url)


def normalize_scrapecreators_fetch_response(
    payload: Any,
    *,
    descriptor: ScrapeCreatorsRouteDescriptor,
    requested_url: str,
    max_chars: int | None = None,
    fetched_at: datetime | None = None,
) -> ScrapeCreatorsNormalizedFetch:
    """Normalize a ScrapeCreators Fetch JSON payload into a bounded ``FetchedDocument``."""
    if max_chars is not None and (
        isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars < 1
    ):
        raise ValueError("max_chars must be a positive integer")
    mapping = _unwrap_payload(payload, descriptor)
    _check_upstream_errors(mapping, descriptor)

    next_cursor = extract_next_cursor(mapping, descriptor)
    canonical_url = resolve_canonical_fetch_url(mapping, descriptor, requested_url)
    title, content, raw_meta = _select_renderer(descriptor.resource)(mapping, descriptor)

    truncated = False
    if max_chars is not None and len(content) > max_chars:
        content = content[:max_chars]
        truncated = True

    metadata = bound_public_metadata(
        {
            "platform": descriptor.platform,
            "resource": descriptor.resource,
            **({"truncated": True} if truncated else {}),
            **raw_meta,
        }
    )
    resolved_fetched_at = fetched_at if fetched_at is not None else datetime.now(UTC)
    document = FetchedDocument(
        url=cast(Any, canonical_url),
        content=content,
        title=title,
        content_type="text/markdown",
        fetched_at=resolved_fetched_at,
        metadata=metadata,
    )
    provider_metadata: dict[str, Any] = {
        "route_id": descriptor.normalizer or descriptor.route_id,
        "platform": descriptor.platform,
        "resource": descriptor.resource,
    }
    if next_cursor is not None:
        provider_metadata["next_cursor"] = next_cursor
    return ScrapeCreatorsNormalizedFetch(
        document=document,
        provider_metadata=provider_metadata,
        next_cursor=next_cursor,
        truncated=truncated,
    )
