"""ScrapeCreators route descriptors for Meta, LinkedIn, and GitHub families (47 ops)."""

from __future__ import annotations

from typing import Final

from polyweb.models.scrapecreators.descriptor import (
    GOOGLE_DATE_POSTED_VALUES,
    TRANSCRIPT_DEADLINE,
    CursorSpec,
    FamilyBuilder,
    PricingSpec,
    ScrapeCreatorsRouteDescriptor,
    post_fallback_route,
)

_FB_MAIN_HOSTS: Final[tuple[str, ...]] = (
    "facebook.com",
    "www.facebook.com",
    "m.facebook.com",
    "mbasic.facebook.com",
    "web.facebook.com",
    "fb.com",
)
_FB_POST_HOSTS: Final[tuple[str, ...]] = (*_FB_MAIN_HOSTS, "fb.watch")
_LI_HOSTS: Final[tuple[str, ...]] = ("linkedin.com", "www.linkedin.com", "m.linkedin.com")
_GH_HOSTS: Final[tuple[str, ...]] = ("github.com", "www.github.com")

_LI = FamilyBuilder("linkedin", "linkedin", _LI_HOSTS)
_LI_ADS = FamilyBuilder("linkedin_ad_library", "linkedin", _LI_HOSTS)
_FB = FamilyBuilder("facebook", "facebook", _FB_MAIN_HOSTS)
_FB_MKT = FamilyBuilder("facebook_marketplace", "facebook", _FB_MAIN_HOSTS)
_FB_EVT = FamilyBuilder("facebook_events", "facebook", _FB_MAIN_HOSTS)
_FB_ADS = FamilyBuilder("facebook_ad_library", "facebook", _FB_MAIN_HOSTS)
_GH = FamilyBuilder("github", "github", _GH_HOSTS)

_CUR_STR = CursorSpec("cursor")
_CUR_INT = CursorSpec("cursor", wire_type="integer")
_CUR_POST = CursorSpec("cursor", post_overflow=True)
_CUR_FB_NEXT = CursorSpec("cursor", alias_wire_params=("next_page_id",))
_SHORT_AI = PricingSpec(1, ai_mode="short_free_long_paid")
_SHORT_AI_EMPTY_FREE = PricingSpec(1, ai_mode="short_free_long_paid", empty_free=True)

_FB_AD_SORT = ("total_impressions", "relevancy_monthly_grouped")
_FB_AD_STATUS = ("ALL", "ACTIVE", "INACTIVE")
_FB_AD_MEDIA = ("ALL", "IMAGE", "VIDEO", "MEME", "IMAGE_AND_MEME", "NONE")
_GH_SINCE = ("daily", "weekly", "monthly")

_FB_AD_SEARCH = _FB_ADS.search(
    "ad_library",
    "/v1/facebook/adLibrary/search/ads",
    opts="sort_by,search_type,ad_type,country,language,status,media_type,start_date,end_date,trim",
    enums=(
        ("sort_by", _FB_AD_SORT),
        ("search_type", ("keyword_unordered", "keyword_exact_phrase")),
        ("ad_type", ("all", "political_and_issue_ads")),
        ("status", _FB_AD_STATUS),
        ("media_type", _FB_AD_MEDIA),
    ),
    cursor=_CUR_POST,
    post_fallback=True,
)
_FB_AD_COMPANY = _FB_ADS.search(
    "ad_company_ads",
    "/v1/facebook/adLibrary/company/ads",
    query=None,
    opts="page_id->pageId,company_name->companyName,country,status,media_type,language,sort_by,start_date,end_date,trim",
    enums=(("status", _FB_AD_STATUS), ("media_type", _FB_AD_MEDIA), ("sort_by", _FB_AD_SORT)),
    any_of=(("page_id", "company_name"),),
    cursor=_CUR_POST,
    post_fallback=True,
)

META_PROFESSIONAL_ROUTES: Final[tuple[ScrapeCreatorsRouteDescriptor, ...]] = (
    # LinkedIn (8) + LinkedIn Ad Library (2)
    _LI.fetch("profile", "/v1/linkedin/profile", "/in/{handle}", default=True, vol="profile"),
    _LI.fetch("company", "/v1/linkedin/company", "/company/{slug}", default=True, vol="profile"),
    _LI.fetch(
        "company_posts",
        "/v1/linkedin/company/posts",
        "/company/{slug}/posts/",
        cursor=CursorSpec(
            "page", wire_type="integer", min_value=1, max_value=7, accepts_page_option=True
        ),
        vol="feed",
    ),
    _LI.search(
        "jobs",
        "/v1/linkedin/search/jobs",
        opts="location,date_posted,company_id",
        enums=(("date_posted", ("last-24-hours", "last-week")),),
        cursor=CursorSpec("cursor", wire_type="integer", min_value=0, max_value=990),
    ),
    _LI.search(
        "posts",
        "/v1/linkedin/search/posts",
        opts="date_posted",
        enums=(("date_posted", GOOGLE_DATE_POSTED_VALUES),),
        cursor=CursorSpec("cursor", wire_type="integer", min_value=1, max_value=11),
    ),
    _LI.fetch("post", "/v1/linkedin/post", "/posts/{slug}", default=True),
    _LI.fetch("job", "/v1/linkedin/job", "/jobs/view/{id}", default=True),
    _LI.fetch(
        "transcript",
        "/v1/linkedin/post/transcript",
        "/posts/{slug}",
        pricing=PricingSpec(1, ai_mode="native_only", empty_free=True),
        vol="transcript",
        deadline=TRANSCRIPT_DEADLINE,
    ),
    _LI_ADS.search(
        "ads",
        "/v1/linkedin/ads/search",
        query="keyword",
        opts="company,company_id->companyId,countries,start_date->startDate,end_date->endDate",
        paired="start_date+end_date",
        cursor=CursorSpec("paginationToken"),
    ),
    _LI_ADS.fetch("ad", "/v1/linkedin/ad", "/ad-library/detail/{id}", default=True),
    # Facebook (14)
    _FB.fetch(
        "profile",
        "/v1/facebook/profile",
        "/{page}",
        default=True,
        opts="get_business_hours,include_gated_profile",
        vol="profile",
        cache=True,
    ),
    _FB.fetch(
        "reels", "/v1/facebook/profile/reels", "/{page}/reels/", cursor=_CUR_FB_NEXT, vol="feed"
    ),
    _FB.fetch(
        "videos", "/v1/facebook/profile/videos", "/{page}/videos/", cursor=_CUR_STR, vol="feed"
    ),
    _FB.search("videos", "/v1/facebook/search/videos", cursor=_CUR_STR),
    _FB.fetch(
        "photos", "/v1/facebook/profile/photos", "/{page}/photos/", cursor=_CUR_FB_NEXT, vol="feed"
    ),
    _FB.fetch(
        "posts",
        "/v1/facebook/profile/posts",
        "/{page}",
        opts="page_id->pageId",
        cursor=_CUR_STR,
        vol="feed",
    ),
    _FB.fetch(
        "profile_events",
        "/v1/facebook/profile/events",
        "/{page}/events/",
        cursor=_CUR_STR,
        vol="feed",
    ),
    _FB.fetch(
        "post",
        "/v1/facebook/post",
        "/{page}/posts/{id}",
        hosts=_FB_POST_HOSTS,
        default=True,
        opts="allow_long_transcription,get_transcript",
        companions="allow_long_transcription:get_transcript",
        pricing=_SHORT_AI,
        cache=True,
    ),
    _FB.fetch(
        "transcript",
        "/v1/facebook/post/transcript",
        "/{page}/posts/{id}",
        hosts=_FB_POST_HOSTS,
        opts="allow_long_transcription",
        pricing=_SHORT_AI_EMPTY_FREE,
        vol="transcript",
        cache=True,
        deadline=TRANSCRIPT_DEADLINE,
    ),
    _FB.fetch(
        "comments",
        "/v1/facebook/post/comments",
        "/{page}/posts/{id}",
        hosts=_FB_POST_HOSTS,
        opts="feedback_id,sort_by->sort",
        enums=(("sort_by", ("most_relevant", "all")),),
        cursor=_CUR_STR,
        vol="comments",
    ),
    _FB.fetch(
        "comment_replies",
        "/v1/facebook/post/comment/replies",
        "/{page}/posts/{id}",
        hosts=_FB_POST_HOSTS,
        wire=None,
        opts="feedback_id,expansion_token",
        req="feedback_id,expansion_token",
        cursor=_CUR_STR,
        vol="comments",
    ),
    _FB.fetch(
        "group", "/v1/facebook/group", "/groups/{id}", default=True, opts="group_id", vol="profile"
    ),
    _FB.fetch(
        "group_posts",
        "/v1/facebook/group/posts",
        "/groups/{id}",
        opts="group_id,sort_by",
        enums=(
            (
                "sort_by",
                ("TOP_POSTS", "RECENT_ACTIVITY", "CHRONOLOGICAL", "CHRONOLOGICAL_LISTINGS"),
            ),
        ),
        cursor=_CUR_STR,
        vol="feed",
    ),
    _FB.fetch("answers", "/v1/facebook/answers", "/answers/{slug}", default=True),
    # Facebook Marketplace (3)
    _FB_MKT.search("marketplace_locations", "/v1/facebook/marketplace/location/search"),
    _FB_MKT.search(
        "marketplace",
        "/v1/facebook/marketplace/search",
        opts="lat,lng,category_id,radius_km,min_price,max_price,sort_by,delivery_method,condition,date_listed,availability",
        req="lat,lng",
        enums=(
            (
                "sort_by",
                (
                    "suggested",
                    "distance_ascend",
                    "creation_time_descend",
                    "price_ascend",
                    "price_descend",
                ),
            ),
            ("delivery_method", ("all", "local_pickup", "shipping")),
            ("condition", ("new", "used_like_new", "used_good", "used_fair")),
            (
                "date_listed",
                ("all", "1", "7", "30", "last_24_hours", "last_7_days", "last_30_days"),
            ),
            ("availability", ("available", "sold", "all")),
        ),
        cursor=_CUR_STR,
    ),
    _FB_MKT.fetch(
        "marketplace_item",
        "/v1/facebook/marketplace/item",
        "/marketplace/item/{id}",
        default=True,
        opts="item_id->id",
    ),
    # Facebook Events (3)
    _FB_EVT.search("events", "/v1/facebook/events/search", cursor=_CUR_STR),
    _FB_EVT.fetch(
        "events",
        "/v1/facebook/events",
        "/events/explore/{city}/{id}",
        default=True,
        opts="time_window->time",
        enums=(("time_window", ("today", "this_week", "next_week")),),
        cursor=_CUR_STR,
        vol="feed",
    ),
    _FB_EVT.fetch(
        "event_details",
        "/v1/facebook/event/details",
        "/events/{id}",
        default=True,
        opts="item_id->id",
    ),
    # Facebook Ad Library (7 = 5 GET + 2 POST fallbacks)
    _FB_ADS.fetch(
        "ad",
        "/v1/facebook/adLibrary/ad",
        "/ads/library/?id={id}",
        default=True,
        opts="item_id->id,allow_long_transcription,get_transcript,trim",
        companions="allow_long_transcription:get_transcript",
        pricing=_SHORT_AI,
        cache=True,
    ),
    _FB_ADS.fetch(
        "ad_transcript",
        "/v1/facebook/adLibrary/ad/transcript",
        "/ads/library/?id={id}",
        opts="item_id->id,allow_long_transcription",
        pricing=_SHORT_AI_EMPTY_FREE,
        vol="transcript",
        cache=True,
        deadline=TRANSCRIPT_DEADLINE,
    ),
    _FB_AD_SEARCH,
    post_fallback_route(_FB_AD_SEARCH),
    _FB_AD_COMPANY,
    post_fallback_route(_FB_AD_COMPANY),
    _FB_ADS.search("ad_companies", "/v1/facebook/adLibrary/search/companies"),
    # GitHub (10)
    _GH.fetch(
        "profile", "/v1/github/user", "/{handle}", default=True, opts="handle", vol="profile"
    ),
    _GH.fetch(
        "repositories",
        "/v1/github/user/repositories",
        "/{handle}?tab=repositories",
        opts="handle,repo_type->type,sort_by->sort,direction",
        enums=(
            ("repo_type", ("owner", "all", "member")),
            ("sort_by", ("created", "updated", "pushed", "full_name")),
            ("direction", ("asc", "desc")),
        ),
        cursor=_CUR_INT,
        vol="feed",
    ),
    _GH.fetch(
        "pull_requests",
        "/v1/github/user/pull-requests",
        "/{handle}",
        wire="handle",
        opts="since,until",
        cursor=_CUR_INT,
        vol="feed",
    ),
    _GH.fetch(
        "activity",
        "/v1/github/user/activity",
        "/{handle}",
        opts="handle,year",
        cursor=_CUR_INT,
        vol="feed",
    ),
    _GH.fetch(
        "followers",
        "/v1/github/user/followers",
        "/{handle}?tab=followers",
        opts="handle",
        cursor=_CUR_INT,
        vol="feed",
    ),
    _GH.fetch(
        "following",
        "/v1/github/user/following",
        "/{handle}?tab=following",
        opts="handle",
        cursor=_CUR_INT,
        vol="feed",
    ),
    _GH.fetch(
        "contributions",
        "/v1/github/user/contributions",
        "/{handle}",
        opts="handle,year",
        vol="profile",
    ),
    _GH.fetch("repository", "/v1/github/repository", "/{owner}/{repo}", default=True),
    _GH.fetch(
        "trending_repositories",
        "/v1/github/trending/repositories",
        "/trending",
        wire=None,
        default=True,
        opts="language,since,spoken_language_code",
        enums=(("since", _GH_SINCE),),
        vol="realtime",
    ),
    _GH.fetch(
        "trending_developers",
        "/v1/github/trending/developers",
        "/trending/developers",
        wire=None,
        default=True,
        opts="language,since",
        enums=(("since", _GH_SINCE),),
        vol="realtime",
    ),
)
