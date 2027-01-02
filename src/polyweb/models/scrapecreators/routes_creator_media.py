"""ScrapeCreators descriptors for streaming, audio, creator, commerce, and excluded routes."""

from __future__ import annotations

from typing import Final

from polyweb.models.scrapecreators.descriptor import (
    APPLE_MUSIC_SEARCH_TYPES,
    TRANSCRIPT_DEADLINE,
    CursorSpec,
    FamilyBuilder,
    PricingSpec,
    ScrapeCreatorsRouteDescriptor,
    deferred_route,
    internal_route,
)

_TW_MAIN_HOSTS: Final[tuple[str, ...]] = ("twitch.tv", "www.twitch.tv", "m.twitch.tv")
_TW_CLIP_HOSTS: Final[tuple[str, ...]] = (*_TW_MAIN_HOSTS, "clips.twitch.tv")
_TW = FamilyBuilder("twitch", "twitch", _TW_MAIN_HOSTS)
_KK = FamilyBuilder("kick", "kick", ("kick.com", "www.kick.com"))
_AM = FamilyBuilder("apple_music", "apple_music", ("music.apple.com",))
_SP = FamilyBuilder("spotify", "spotify", ("open.spotify.com",))
_SC = FamilyBuilder(
    "soundcloud", "soundcloud", ("soundcloud.com", "www.soundcloud.com", "m.soundcloud.com")
)
_KW = FamilyBuilder("kwai", "kwai", ("kwai.com", "www.kwai.com", "m.kwai.com", "k.kwai.com"))
_FL_MAIN_HOSTS: Final[tuple[str, ...]] = ("flickr.com", "www.flickr.com")
_FL_POST_HOSTS: Final[tuple[str, ...]] = (*_FL_MAIN_HOSTS, "flic.kr")
_FL = FamilyBuilder("flickr", "flickr", _FL_MAIN_HOSTS)
_SN_MAIN_HOSTS: Final[tuple[str, ...]] = ("snapchat.com", "www.snapchat.com")
_SN_PROFILE_HOSTS: Final[tuple[str, ...]] = (*_SN_MAIN_HOSTS, "story.snapchat.com")
_SN_SPOT_HOSTS: Final[tuple[str, ...]] = (*_SN_MAIN_HOSTS, "t.snapchat.com")
_SN = FamilyBuilder("snapchat", "snapchat", _SN_MAIN_HOSTS)
_TG = FamilyBuilder("telegram", "telegram", ("t.me", "telegram.me"))
_CS = FamilyBuilder("cosmos", "cosmos", ("cosmos.so", "www.cosmos.so"))
_AZ = FamilyBuilder(
    "amazon_shop",
    "amazon",
    (
        "amazon.com",
        "www.amazon.com",
        "amazon.co.uk",
        "www.amazon.co.uk",
        "amazon.ca",
        "www.amazon.ca",
        "amazon.de",
        "www.amazon.de",
    ),
)

_CUR_STR = CursorSpec("cursor")
_CUR_INT = CursorSpec("cursor", wire_type="integer")
_AI_FB = PricingSpec(1, ai_mode="fallback_ai_long_paid", empty_free=True)

CREATOR_MEDIA_ROUTES: Final[tuple[ScrapeCreatorsRouteDescriptor, ...]] = (
    # Twitch (5)
    _TW.fetch(
        "profile",
        "/v1/twitch/profile",
        "/{handle}",
        wire="handle",
        default=True,
        vol="profile",
        cache=True,
    ),
    _TW.fetch(
        "videos",
        "/v1/twitch/user/videos",
        "/{handle}/videos",
        wire="handle",
        opts="filter_by,sort_by",
        enums=(("filter_by", ("HIGHLIGHT", "ARCHIVE", "UPLOAD")), ("sort_by", ("TIME", "VIEWS"))),
        vol="feed",
    ),
    _TW.fetch(
        "schedule", "/v1/twitch/user/schedule", "/{handle}/schedule", wire="handle", vol="feed"
    ),
    _TW.fetch(
        "transcript",
        "/v1/twitch/clip/transcript",
        "/{handle}/clip/{slug}",
        hosts=_TW_CLIP_HOSTS,
        opts="allow_long_transcription,use_ai_as_fallback",
        companions="allow_long_transcription:use_ai_as_fallback",
        pricing=_AI_FB,
        vol="transcript",
        deadline=TRANSCRIPT_DEADLINE,
    ),
    _TW.fetch(
        "clip",
        "/v1/twitch/clip",
        "/{handle}/clip/{slug}",
        hosts=_TW_CLIP_HOSTS,
        default=True,
        cache=True,
    ),
    # Kick (5)
    _KK.fetch(
        "follower_count",
        "/v1/kick/channel/follower-count",
        "/{handle}",
        default=True,
        vol="profile",
    ),
    _KK.fetch("live", "/v1/kick/livestream", "/{handle}", vol="realtime"),
    _KK.fetch("video", "/v1/kick/video", "/{handle}/videos/{id}", default=True),
    _KK.fetch(
        "transcript",
        "/v1/kick/clip/transcript",
        "/{handle}/clips/{id}",
        opts="allow_long_transcription,use_ai_as_fallback",
        companions="allow_long_transcription:use_ai_as_fallback",
        pricing=_AI_FB,
        vol="transcript",
        deadline=TRANSCRIPT_DEADLINE,
    ),
    _KK.fetch("clip", "/v1/kick/clip", "/{handle}/clips/{id}", default=True),
    # Apple Music (4)
    _AM.fetch(
        "artist",
        "/v1/apple-music/artist",
        "/{region}/artist/{slug}/{id}",
        default=True,
        opts="item_id->id",
        vol="profile",
    ),
    _AM.fetch(
        "album",
        "/v1/apple-music/album",
        "/{region}/album/{slug}/{id}",
        default=True,
        opts="item_id->id",
    ),
    _AM.fetch(
        "track",
        "/v1/apple-music/track",
        "/{region}/song/{slug}/{id}",
        default=True,
        opts="item_id->id",
    ),
    _AM.search(
        "search",
        "/v1/apple-music/search",
        default=True,
        opts="result_type->type",
        doc_values=(("result_type", APPLE_MUSIC_SEARCH_TYPES),),
    ),
    # Spotify (8)
    _SP.fetch("profile", "/v1/spotify/profile", "/user/{id}", default=True, vol="profile"),
    _SP.fetch(
        "artist",
        "/v1/spotify/artist",
        "/artist/{id}",
        default=True,
        opts="item_id->id",
        vol="profile",
    ),
    _SP.fetch("track", "/v1/spotify/track", "/track/{id}", default=True, opts="item_id->id"),
    _SP.fetch("album", "/v1/spotify/album", "/album/{id}", default=True, opts="item_id->id"),
    _SP.fetch(
        "playlist",
        "/v1/spotify/playlist",
        "/playlist/{id}",
        default=True,
        opts="item_id->id",
        cursor=_CUR_STR,
        vol="feed",
    ),
    _SP.search("search", "/v1/spotify/search", default=True),
    _SP.fetch(
        "podcast",
        "/v1/spotify/podcast",
        "/show/{id}",
        default=True,
        opts="item_id->id",
        vol="profile",
    ),
    _SP.fetch(
        "podcast_episodes",
        "/v1/spotify/podcast/episodes",
        "/show/{id}",
        opts="item_id->id",
        cursor=_CUR_INT,
        vol="feed",
    ),
    # SoundCloud (3)
    _SC.fetch(
        "artist", "/v1/soundcloud/artist", "/{handle}", default=True, opts="handle", vol="profile"
    ),
    _SC.fetch(
        "artist_tracks",
        "/v1/soundcloud/artist/tracks",
        "/{handle}/tracks",
        opts="handle",
        cursor=_CUR_STR,
        vol="feed",
    ),
    _SC.fetch("track", "/v1/soundcloud/track", "/{handle}/{slug}", default=True),
    # Kwai (3)
    _KW.fetch(
        "profile", "/v1/kwai/profile", "/@{handle}", default=True, opts="handle", vol="profile"
    ),
    _KW.fetch(
        "posts",
        "/v1/kwai/user/posts",
        "/@{handle}",
        opts="handle,count",
        cursor=_CUR_STR,
        vol="feed",
    ),
    _KW.fetch("post", "/v1/kwai/post", "/@{handle}/video/{id}", default=True),
    # Flickr (4)
    _FL.search("search", "/v1/flickr/search", default=True, cursor=_CUR_STR),
    _FL.fetch(
        "post",
        "/v1/flickr/post",
        "/photos/{handle}/{id}",
        hosts=_FL_POST_HOSTS,
        default=True,
    ),
    _FL.fetch("profile", "/v1/flickr/profile", "/people/{handle}", default=True, vol="profile"),
    _FL.fetch("posts", "/v1/flickr/user/posts", "/photos/{handle}", cursor=_CUR_STR, vol="feed"),
    # Snapchat (3)
    _SN.fetch(
        "profile",
        "/v1/snapchat/profile",
        "/add/{handle}",
        hosts=_SN_PROFILE_HOSTS,
        wire="handle",
        default=True,
        vol="profile",
    ),
    _SN.fetch(
        "spotlight",
        "/v1/snapchat/spotlight",
        "/spotlight/{id}",
        hosts=_SN_SPOT_HOSTS,
        default=True,
    ),
    _SN.fetch(
        "comments",
        "/v1/snapchat/spotlight/comments",
        "/spotlight/{id}",
        hosts=_SN_SPOT_HOSTS,
        cursor=_CUR_STR,
        vol="comments",
    ),
    # Telegram (3)
    _TG.fetch(
        "channel",
        "/v1/telegram/channel",
        "/{handle}",
        wire="handle",
        default=True,
        vol="profile",
        cache=True,
    ),
    _TG.fetch(
        "posts",
        "/v1/telegram/channel/posts",
        "/s/{handle}",
        wire="handle",
        cursor=_CUR_STR,
        vol="feed",
        cache=True,
    ),
    _TG.fetch("post", "/v1/telegram/post", "/{handle}/{id}", default=True, cache=True),
    # Cosmos (7)
    _CS.fetch(
        "profile", "/v1/cosmos/profile", "/{handle}", wire="handle", default=True, vol="profile"
    ),
    _CS.fetch(
        "posts",
        "/v1/cosmos/user/posts",
        "/{handle}/elements",
        wire="handle",
        cursor=_CUR_STR,
        vol="feed",
    ),
    _CS.fetch(
        "clusters",
        "/v1/cosmos/user/clusters",
        "/{handle}/clusters",
        wire="handle",
        cursor=_CUR_STR,
        vol="feed",
    ),
    _CS.fetch("post", "/v1/cosmos/post", "/e/{id}", default=True),
    _CS.fetch("cluster", "/v1/cosmos/cluster", "/{handle}/{cluster}", default=True, vol="feed"),
    _CS.fetch(
        "cluster_posts",
        "/v1/cosmos/cluster/posts",
        "/{handle}/{cluster}",
        cursor=_CUR_STR,
        vol="feed",
    ),
    _CS.search("search", "/v1/cosmos/search", default=True, cursor=_CUR_STR),
    # Amazon Shop (1)
    _AZ.fetch(
        "shop",
        "/v1/amazon/shop",
        "/shop/{handle}",
        default=True,
        cursor=CursorSpec("pageToken"),
        vol="feed",
    ),
    # Link-in-Bio (5)
    FamilyBuilder("linktree", "linktree", ("linktr.ee", "www.linktr.ee")).fetch(
        "link_in_bio", "/v1/linktree", "/{handle}", default=True, vol="link_in_bio", cache=True
    ),
    FamilyBuilder("komi", "komi", ("komi.io", "www.komi.io")).fetch(
        "link_in_bio", "/v1/komi", "/{handle}", default=True, vol="link_in_bio", cache=True
    ),
    FamilyBuilder("pillar", "pillar", ("pillar.io", "www.pillar.io")).fetch(
        "link_in_bio", "/v1/pillar", "/{handle}", default=True, vol="link_in_bio", cache=True
    ),
    FamilyBuilder("linkbio", "linkbio", ("lnk.bio", "www.lnk.bio")).fetch(
        "link_in_bio", "/v1/linkbio", "/{handle}", default=True, vol="link_in_bio", cache=True
    ),
    FamilyBuilder("linkme", "linkme", ("link.me", "www.link.me")).fetch(
        "link_in_bio", "/v1/linkme", "/{handle}", default=True, vol="link_in_bio", cache=True
    ),
    # Creator Tools — explicitly deferred (3)
    deferred_route(
        "find_social_profiles",
        "/v1/find-social-profiles",
        extra_wire="platform,handle",
        base_credits=10,
        cache=True,
        reason="Deferred to Phase 2 (Answers): multi-source enrichment across platforms.",
    ),
    deferred_route(
        "find_creator_emails",
        "/v1/find-creator-emails",
        extra_wire="platform,handle",
        base_credits=10,
        cache=True,
        reason="Deferred to Phase 2 (Answers): multi-source enrichment returning contact emails.",
    ),
    deferred_route(
        "detect_age_gender",
        "/v1/detect-age-gender",
        extra_wire="url",
        base_credits=1,
        cache=False,
        reason="Deferred: AI demographic inference excluded from Search/Fetch primitives.",
    ),
    # Account — internal only, excluded from public routing (4)
    internal_route(
        "credit_balance",
        "/v1/account/credit-balance",
        reason="Internal account telemetry for LimitSyncService; excluded from public routing.",
    ),
    internal_route(
        "api_usage",
        "/v1/account/get-api-usage",
        extra_wire="endpoint,statusCode,page",
        reason="Internal account telemetry; excluded from public routing.",
    ),
    internal_route(
        "daily_usage_count",
        "/v1/account/get-daily-usage-count",
        reason="Internal account telemetry; excluded from public routing.",
    ),
    internal_route(
        "most_used_routes",
        "/v1/account/get-most-used-routes",
        extra_wire="start_time,end_time",
        reason="Internal account telemetry; excluded from public routing.",
    ),
)
