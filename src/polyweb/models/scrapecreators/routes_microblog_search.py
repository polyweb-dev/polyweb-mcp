"""ScrapeCreators route descriptors for Google, microblog, Reddit, and Pinterest (38 ops)."""

from __future__ import annotations

from typing import Final

from polyweb.models.scrapecreators.descriptor import (
    GOOGLE_DATE_POSTED_VALUES,
    TRANSCRIPT_DEADLINE,
    CursorSpec,
    FamilyBuilder,
    OptionMultiplier,
    PricingSpec,
    ScrapeCreatorsRouteDescriptor,
    post_fallback_route,
)

_G = FamilyBuilder("google", "google")
_G_ADS = FamilyBuilder("google_ad_library", "google", ("adstransparency.google.com",))
_X = FamilyBuilder(
    "twitter",
    "twitter",
    ("x.com", "www.x.com", "mobile.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"),
)
_RD_MAIN_HOSTS: Final[tuple[str, ...]] = (
    "reddit.com",
    "www.reddit.com",
    "old.reddit.com",
    "m.reddit.com",
)
_RD_POST_HOSTS: Final[tuple[str, ...]] = (*_RD_MAIN_HOSTS, "redd.it")
_RD_VIDEO_HOSTS: Final[tuple[str, ...]] = (*_RD_POST_HOSTS, "v.redd.it")
_RD = FamilyBuilder("reddit", "reddit", _RD_MAIN_HOSTS)
_TS = FamilyBuilder("truthsocial", "truthsocial", ("truthsocial.com", "www.truthsocial.com"))
_TH = FamilyBuilder(
    "threads", "threads", ("threads.net", "www.threads.net", "threads.com", "www.threads.com")
)
_BS = FamilyBuilder("bluesky", "bluesky", ("bsky.app",))
_PI_MAIN_HOSTS: Final[tuple[str, ...]] = ("pinterest.com", "www.pinterest.com")
_PI_PIN_HOSTS: Final[tuple[str, ...]] = (*_PI_MAIN_HOSTS, "pin.it")
_PI = FamilyBuilder("pinterest", "pinterest", _PI_MAIN_HOSTS)

_CUR_STR = CursorSpec("cursor")
_RD_TF = ("all", "day", "week", "month", "year")

_REDDIT_COMMENTS = _RD.fetch(
    "comments",
    "/v1/reddit/post/comments",
    "/r/{subreddit}/comments/{id}/{slug}/",
    hosts=_RD_POST_HOSTS,
    opts="sort_by->sort,trim",
    enums=(("sort_by", ("confidence", "top", "new", "old", "controversial", "qa")),),
    cursor=CursorSpec("cursor", post_overflow=True),
    vol="comments",
    post_fallback=True,
)

MICROBLOG_SEARCH_ROUTES: Final[tuple[ScrapeCreatorsRouteDescriptor, ...]] = (
    # Google (1) + Google Ad Library (3)
    _G.search(
        "search",
        "/v1/google/search",
        default=True,
        opts="region,date_posted",
        enums=(("date_posted", GOOGLE_DATE_POSTED_VALUES),),
        cursor=CursorSpec(
            "page", wire_type="integer", min_value=1, max_value=11, accepts_page_option=True
        ),
    ),
    _G_ADS.search(
        "company_ads",
        "/v1/google/company/ads",
        query=None,
        opts="domain,advertiser_id,topic,region,start_date,end_date,ad_platform->platform,format,get_ad_details",
        any_of=(("domain", "advertiser_id"),),
        enums=(
            ("topic", ("all", "political")),
            (
                "ad_platform",
                ("google_maps", "google_play", "google_search", "google_shopping", "youtube"),
            ),
            ("format", ("text", "image", "video")),
        ),
        when_eq_req=(("topic", "political", "region"),),
        cursor=_CUR_STR,
        pricing=PricingSpec(1, (OptionMultiplier("get_ad_details", 25),)),
    ),
    _G_ADS.fetch(
        "ad",
        "/v1/google/ad",
        "/advertiser/{advertiser_id}/creative/{creative_id}",
        default=True,
        cache=True,
    ),
    _G_ADS.search("ad_advertisers", "/v1/google/adLibrary/advertisers/search", opts="region"),
    # Twitter / X (7)
    _X.search(
        "posts",
        "/v1/twitter/search/posts",
        default=True,
        cursor=CursorSpec("cursor", wire_type="integer", min_value=1, max_value=11),
    ),
    _X.fetch(
        "profile",
        "/v1/twitter/profile",
        "/{handle}",
        wire="handle",
        default=True,
        vol="profile",
        cache=True,
    ),
    _X.fetch(
        "posts", "/v1/twitter/user-tweets", "/{handle}", wire="handle", opts="trim", vol="feed"
    ),
    _X.fetch(
        "post", "/v1/twitter/tweet", "/{handle}/status/{id}", default=True, opts="trim", cache=True
    ),
    _X.fetch(
        "transcript",
        "/v1/twitter/tweet/transcript",
        "/{handle}/status/{id}",
        opts="allow_long_transcription",
        pricing=PricingSpec(1, ai_mode="ai_only_long_paid", empty_free=True),
        vol="transcript",
        cache=True,
        deadline=TRANSCRIPT_DEADLINE,
    ),
    _X.fetch(
        "community", "/v1/twitter/community", "/i/communities/{id}", default=True, vol="profile"
    ),
    _X.fetch("community_posts", "/v1/twitter/community/tweets", "/i/communities/{id}", vol="feed"),
    # Reddit (9 = 8 GET + 1 POST fallback)
    _RD.fetch("profile", "/v1/reddit/profile", "/user/{handle}", default=True, vol="profile"),
    _RD.fetch(
        "subreddit_details",
        "/v1/reddit/subreddit/details",
        "/r/{subreddit}/about",
        opts="subreddit",
        vol="profile",
        cache=True,
    ),
    _RD.fetch(
        "subreddit",
        "/v1/reddit/subreddit",
        "/r/{subreddit}",
        wire="subreddit",
        default=True,
        opts="timeframe,sort_by->sort,trim",
        enums=(("timeframe", _RD_TF), ("sort_by", ("best", "hot", "new", "top", "rising"))),
        cursor=CursorSpec("after"),
        vol="feed",
        cache=True,
    ),
    _RD.search(
        "subreddit",
        "/v1/reddit/subreddit/search",
        opts="subreddit,sort_by->sort,timeframe",
        req="subreddit",
        enums=(
            ("sort_by", ("relevance", "hot", "top", "new", "comments")),
            ("timeframe", ("all", "year", "month", "week", "day", "hour")),
        ),
        cursor=_CUR_STR,
    ),
    _RD.fetch(
        "post",
        "/v1/reddit/post",
        "/r/{subreddit}/comments/{id}/{slug}/",
        hosts=_RD_VIDEO_HOSTS,
        default=True,
    ),
    _REDDIT_COMMENTS,
    post_fallback_route(_REDDIT_COMMENTS),
    _RD.fetch(
        "transcript",
        "/v1/reddit/post/transcript",
        "/r/{subreddit}/comments/{id}/{slug}/",
        hosts=_RD_VIDEO_HOSTS,
        opts="language",
        pricing=PricingSpec(1, ai_mode="native_only", empty_free=True),
        vol="transcript",
        cache=True,
        deadline=TRANSCRIPT_DEADLINE,
    ),
    _RD.search(
        "search",
        "/v1/reddit/search",
        default=True,
        opts="filter,sort_by->sort,timeframe,trim",
        enums=(
            ("filter", ("posts", "comments")),
            ("sort_by", ("relevance", "new", "top", "comment_count")),
            ("timeframe", _RD_TF),
        ),
        cursor=CursorSpec("after"),
    ),
    # Truth Social (3)
    _TS.fetch(
        "profile",
        "/v1/truthsocial/profile",
        "/@{handle}",
        wire="handle",
        default=True,
        vol="profile",
    ),
    _TS.fetch(
        "posts",
        "/v1/truthsocial/user/posts",
        "/@{handle}",
        wire="handle",
        opts="user_id,trim",
        cursor=CursorSpec("next_max_id"),
        vol="feed",
    ),
    _TS.fetch(
        "post",
        "/v1/truthsocial/post",
        "/@{handle}/posts/{id}",
        default=True,
        opts="download_media",
        pricing=PricingSpec(1, (OptionMultiplier("download_media", 10),)),
    ),
    # Threads (5)
    _TH.fetch(
        "profile",
        "/v1/threads/profile",
        "/@{handle}",
        wire="handle",
        default=True,
        vol="profile",
        cache=True,
    ),
    _TH.fetch(
        "posts", "/v1/threads/user/posts", "/@{handle}", wire="handle", opts="trim", vol="feed"
    ),
    _TH.fetch(
        "post", "/v1/threads/post", "/@{handle}/post/{id}", default=True, opts="trim", cache=True
    ),
    _TH.search("search", "/v1/threads/search", default=True, opts="trim"),
    _TH.search("users", "/v1/threads/search/users"),
    # Bluesky (3)
    _BS.fetch(
        "profile",
        "/v1/bluesky/profile",
        "/profile/{handle}",
        wire="handle",
        default=True,
        vol="profile",
    ),
    _BS.fetch(
        "posts",
        "/v1/bluesky/user/posts",
        "/profile/{handle}",
        wire="handle",
        opts="user_id",
        cursor=_CUR_STR,
        vol="feed",
    ),
    _BS.fetch("post", "/v1/bluesky/post", "/profile/{handle}/post/{id}", default=True),
    # Pinterest (7)
    _PI.search("search", "/v1/pinterest/search", default=True, opts="trim", cursor=_CUR_STR),
    _PI.fetch(
        "pin",
        "/v1/pinterest/pin",
        "/pin/{id}/",
        hosts=_PI_PIN_HOSTS,
        default=True,
        opts="trim",
        cache=True,
    ),
    _PI.fetch(
        "pins",
        "/v1/pinterest/user/pins",
        "/{handle}/_created/",
        wire="handle",
        opts="feed",
        enums=(("feed", ("profile", "created")),),
        cursor=_CUR_STR,
        vol="feed",
    ),
    _PI.fetch(
        "boards",
        "/v1/pinterest/user/boards",
        "/{handle}/_saved/",
        wire="handle",
        opts="trim",
        vol="feed",
    ),
    _PI.fetch("profile", "/v1/pinterest/profile", "/{handle}/", default=True, vol="profile"),
    _PI.fetch("topic", "/v1/pinterest/topic", "/ideas/{topic}/{id}/", default=True, vol="feed"),
    _PI.fetch(
        "board",
        "/v1/pinterest/board",
        "/{handle}/{board}/",
        default=True,
        opts="trim",
        cursor=_CUR_STR,
        vol="feed",
    ),
)
