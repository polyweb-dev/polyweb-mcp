"""Strict, schema-compact Pydantic option models for ScrapeCreators Search and Fetch.

Instead of exploding OpenAPI and inlined MCP schemas into 200+ discriminated
union classes, each primitive exposes one flat ``extra="forbid"`` model whose
``@model_validator`` enforces exact route/option compatibility against the pure
descriptor inventory.
"""

from __future__ import annotations

from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polyweb.models.scrapecreators.descriptor import (
    TIKTOK_AD_LIBRARY_MAX_SAFE_INT,
    ScrapeCreatorsCacheMaxAge,
    ScrapeCreatorsRouteDescriptor,
)
from polyweb.models.scrapecreators.resolver import (
    resolve_fetch_descriptor,
    resolve_search_descriptor,
    validate_standalone_fetch_options,
)

ScrapeCreatorsSearchPlatform = Literal[
    "apple_music",
    "cosmos",
    "facebook",
    "flickr",
    "google",
    "instagram",
    "linkedin",
    "pinterest",
    "reddit",
    "rumble",
    "spotify",
    "threads",
    "tiktok",
    "twitter",
    "youtube",
]

ScrapeCreatorsSearchResource = Literal[
    "ad_advertisers",
    "ad_companies",
    "ad_company_ads",
    "ad_library",
    "ads",
    "channel",
    "company_ads",
    "events",
    "hashtag",
    "jobs",
    "keyword",
    "marketplace",
    "marketplace_locations",
    "popular",
    "posts",
    "profiles",
    "reels",
    "search",
    "shop",
    "subreddit",
    "suggestions",
    "top",
    "typeahead",
    "users",
    "videos",
]

ScrapeCreatorsFetchPlatform = Literal[
    "amazon",
    "apple_music",
    "bluesky",
    "cosmos",
    "facebook",
    "flickr",
    "github",
    "google",
    "instagram",
    "kick",
    "komi",
    "kwai",
    "linkbio",
    "linkedin",
    "linkme",
    "linktree",
    "pillar",
    "pinterest",
    "reddit",
    "rumble",
    "snapchat",
    "soundcloud",
    "spotify",
    "telegram",
    "threads",
    "tiktok",
    "truthsocial",
    "twitch",
    "twitter",
    "youtube",
]

ScrapeCreatorsFetchResource = Literal[
    "activity",
    "ad",
    "ad_transcript",
    "album",
    "answers",
    "artist",
    "artist_tracks",
    "audience",
    "audio_reels",
    "basic_profile",
    "board",
    "boards",
    "channel",
    "clip",
    "cluster",
    "cluster_posts",
    "clusters",
    "collection_videos",
    "comment_replies",
    "comments",
    "community",
    "community_post",
    "community_posts",
    "company",
    "company_posts",
    "contributions",
    "embed",
    "event_details",
    "events",
    "follower_count",
    "followers",
    "following",
    "group",
    "group_posts",
    "highlight_detail",
    "highlights",
    "job",
    "link_in_bio",
    "live",
    "lives",
    "marketplace_item",
    "photos",
    "pin",
    "pins",
    "playlist",
    "playlists",
    "podcast",
    "podcast_episodes",
    "post",
    "post_count",
    "posts",
    "product",
    "product_reviews",
    "profile",
    "profile_events",
    "profile_region",
    "pull_requests",
    "reels",
    "repositories",
    "repository",
    "schedule",
    "shop",
    "shop_products",
    "shorts",
    "showcase",
    "song",
    "song_videos",
    "sponsors",
    "spotlight",
    "subreddit",
    "subreddit_details",
    "tagged_posts",
    "topic",
    "track",
    "transcript",
    "trending",
    "trending_developers",
    "trending_repositories",
    "user_live",
    "video",
    "videos",
]


class _ScrapeCreatorsOptionBase(BaseModel):
    """Strict, secret-safe base for ScrapeCreators caller options."""

    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
        populate_by_name=True,
        hide_input_in_errors=True,
    )

    def _option_values(self) -> dict[str, object]:
        return {
            name: getattr(self, name)
            for name in type(self).model_fields
            if name not in {"platform", "resource"}
        }


class ScrapeCreatorsSearchOptions(_ScrapeCreatorsOptionBase):
    """Strict ScrapeCreators Search options validated against the pinned route table."""

    platform: ScrapeCreatorsSearchPlatform = "google"
    resource: ScrapeCreatorsSearchResource | None = None
    cursor: str | None = Field(default=None, min_length=1, max_length=16_384)
    page: int | None = Field(default=None, ge=1, le=100)
    region: str | None = Field(default=None, min_length=2, max_length=128)
    country: str | None = Field(default=None, min_length=2, max_length=64)
    countries: str | None = Field(default=None, min_length=2, max_length=128)
    language: str | None = Field(default=None, min_length=2, max_length=32)
    date_posted: str | None = Field(default=None, min_length=1, max_length=32)
    upload_date: str | None = Field(default=None, min_length=1, max_length=32)
    start_date: str | None = Field(default=None, min_length=1, max_length=32)
    end_date: str | None = Field(default=None, min_length=1, max_length=32)
    start_time: int | None = Field(default=None, ge=1, le=TIKTOK_AD_LIBRARY_MAX_SAFE_INT)
    end_time: int | None = Field(default=None, ge=1, le=TIKTOK_AD_LIBRARY_MAX_SAFE_INT)
    sort_by: str | None = Field(default=None, min_length=1, max_length=48)
    timeframe: str | None = Field(default=None, min_length=1, max_length=16)
    trim: bool | None = None
    handle: str | None = Field(default=None, min_length=1, max_length=128)
    subreddit: str | None = Field(default=None, min_length=1, max_length=128)
    location: str | None = Field(default=None, min_length=1, max_length=200)
    company: str | None = Field(default=None, min_length=1, max_length=200)
    company_id: str | None = Field(default=None, min_length=1, max_length=128)
    company_name: str | None = Field(default=None, min_length=1, max_length=200)
    page_id: str | None = Field(default=None, min_length=1, max_length=128)
    domain: str | None = Field(default=None, min_length=1, max_length=255)
    advertiser_id: str | None = Field(default=None, min_length=1, max_length=128)
    advertiser_name: str | None = Field(default=None, min_length=1, max_length=200)
    adv_biz_ids: str | None = Field(default=None, min_length=1, max_length=256)
    search_type: str | None = Field(default=None, min_length=1, max_length=48)
    ad_type: str | None = Field(default=None, min_length=1, max_length=48)
    ad_status: str | None = Field(default=None, min_length=1, max_length=32)
    status: str | None = Field(default=None, min_length=1, max_length=32)
    media_type: str | None = Field(default=None, min_length=1, max_length=32)
    format: str | None = Field(default=None, min_length=1, max_length=32)
    topic: str | None = Field(default=None, min_length=1, max_length=32)
    ad_platform: str | None = Field(default=None, min_length=1, max_length=32)
    get_ad_details: bool | None = None
    keyword_only: bool | None = None
    ages: str | None = Field(default=None, min_length=1, max_length=128)
    ad_reach: str | None = Field(default=None, min_length=1, max_length=128)
    gender: str | None = Field(default=None, min_length=1, max_length=16)
    duration: str | None = Field(default=None, min_length=1, max_length=32)
    result_type: str | None = Field(default=None, min_length=1, max_length=32)
    include_extras: bool | None = None
    filter: str | None = Field(default=None, min_length=1, max_length=32)
    lat: float | None = Field(default=None, ge=-90, le=90)
    lng: float | None = Field(default=None, ge=-180, le=180)
    category_id: str | None = Field(default=None, min_length=1, max_length=64)
    radius_km: float | None = Field(default=None, gt=0)
    min_price: float | None = Field(default=None, ge=0)
    max_price: float | None = Field(default=None, ge=0)
    delivery_method: str | None = Field(default=None, min_length=1, max_length=32)
    condition: str | None = Field(default=None, min_length=1, max_length=32)
    date_listed: str | None = Field(default=None, min_length=1, max_length=32)
    availability: str | None = Field(default=None, min_length=1, max_length=32)

    @model_validator(mode="after")
    def _validate_route_compatibility(self) -> Self:
        resolve_search_descriptor(self.platform, self.resource, self._option_values())
        return self


class ScrapeCreatorsFetchOptions(_ScrapeCreatorsOptionBase):
    """Strict ScrapeCreators Fetch options validated against the pinned route table."""

    platform: ScrapeCreatorsFetchPlatform | None = None
    resource: ScrapeCreatorsFetchResource | None = None
    cursor: str | None = Field(default=None, min_length=1, max_length=16_384)
    page: int | None = Field(default=None, ge=1, le=1_000)
    cache_max_age: ScrapeCreatorsCacheMaxAge | None = None
    trim: bool | None = None
    region: str | None = Field(default=None, min_length=2, max_length=16)
    language: str | None = Field(default=None, min_length=2, max_length=32)
    sort_by: str | None = Field(default=None, min_length=1, max_length=48)
    timeframe: str | None = Field(default=None, min_length=1, max_length=16)
    direction: Literal["asc", "desc"] | None = None
    repo_type: Literal["owner", "all", "member"] | None = None
    since: str | None = Field(default=None, min_length=1, max_length=64)
    until: str | None = Field(default=None, min_length=1, max_length=64)
    year: int | None = Field(default=None, ge=2008, le=2100)
    spoken_language_code: str | None = Field(default=None, min_length=2, max_length=16)
    filter_by: Literal["HIGHLIGHT", "ARCHIVE", "UPLOAD"] | None = None
    feed: Literal["profile", "created"] | None = None
    time_window: Literal["today", "this_week", "next_week"] | None = None
    count: int | None = Field(default=None, ge=1, le=50)
    handle: str | None = Field(default=None, min_length=1, max_length=128)
    subreddit: str | None = Field(default=None, min_length=1, max_length=128)
    user_id: str | None = Field(default=None, min_length=1, max_length=128)
    channel_id: str | None = Field(default=None, min_length=1, max_length=128)
    comment_id: str | None = Field(default=None, min_length=1, max_length=128)
    feedback_id: str | None = Field(default=None, min_length=1, max_length=256)
    expansion_token: str | None = Field(default=None, min_length=1, max_length=1_024)
    room_id: str | None = Field(default=None, min_length=1, max_length=128)
    page_id: str | None = Field(default=None, min_length=1, max_length=128)
    group_id: str | None = Field(default=None, min_length=1, max_length=128)
    product_id: str | None = Field(default=None, min_length=1, max_length=128)
    item_id: str | None = Field(default=None, min_length=1, max_length=128)
    include_replies: bool | None = None
    download_media: bool | None = None
    get_transcript: bool | None = None
    original_audio: bool | None = None
    use_ai_as_fallback: bool | None = None
    allow_long_transcription: bool | None = None
    include_pinned: bool | None = None
    require_play_counts: bool | None = None
    include_play_count: bool | None = None
    allow_estimated: bool | None = None
    include_extras: bool | None = None
    get_business_hours: bool | None = None
    include_gated_profile: bool | None = None

    @model_validator(mode="after")
    def _validate_standalone(self) -> Self:
        validate_standalone_fetch_options(self.platform, self.resource, self._option_values())
        return self


def resolve_search_route(
    options: ScrapeCreatorsSearchOptions | None = None,
) -> ScrapeCreatorsRouteDescriptor:
    """Resolve one Search request's ScrapeCreators route descriptor (defaulting to Google)."""
    if options is None:
        return resolve_search_descriptor("google", "search", {})
    return resolve_search_descriptor(options.platform, options.resource, options._option_values())


def resolve_fetch_route(
    url: str,
    options: ScrapeCreatorsFetchOptions | None = None,
) -> ScrapeCreatorsRouteDescriptor:
    """Resolve one Fetch request's ScrapeCreators route descriptor from URL + options."""
    if options is None:
        return resolve_fetch_descriptor(url, values={})
    return resolve_fetch_descriptor(
        url,
        platform=options.platform,
        resource=options.resource,
        values=options._option_values(),
    )
