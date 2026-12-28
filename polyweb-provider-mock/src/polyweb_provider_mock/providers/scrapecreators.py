"""ScrapeCreators mock plugin on ``api.scrapecreators.com``.

100% synthetic wire-accurate fixtures: ``x-api-key`` auth, two isolated prepaid
teams (keys A/B/capped on ``sc-team-alpha``, key C on ``sc-team-beta``),
``text/plain`` JSON on ``/v1/account/credit-balance``, clocked shared cache
(``cache_max_age``), 0/1/10/15/25/26-credit tiers, per-key vs team 402 envelopes,
429/500/503 with ``Retry-After``, 404 with ``success: true``, charged 2xx errors,
and GET/POST cursor pagination across 17 platforms.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from http import HTTPStatus
from typing import Any, ClassVar, Final, Literal
from urllib.parse import parse_qs, urlsplit

from fastapi import APIRouter
from starlette.requests import Request

from polyweb_provider_mock import content
from polyweb_provider_mock.access import AdminAccess
from polyweb_provider_mock.models import AccountSeed, KeyFormat, KeySeed, PriceRule, ProviderSeed
from polyweb_provider_mock.providers.base import (
    Credentials,
    ErrorContext,
    ErrorKind,
    MockResponse,
    Operation,
    OperationContext,
    ProviderPlugin,
    header_value,
)
from polyweb_provider_mock.store import MockStore

__all__ = ["PLUGIN", "ScrapeCreatorsPlugin"]

_PROVIDER: Final = "scrapecreators"
_HOSTS: Final = frozenset({"api.scrapecreators.com"})
_USD_PER_CREDIT: Final = Decimal("0.00188")
_CACHE_BUCKETS: Final[dict[str, int]] = {"1d": 1, "3d": 3, "7d": 7, "14d": 14, "30d": 30}
_EU_AD_REGIONS: Final = frozenset(
    re.findall(r"[A-Z]{2}", "ATBEBGCYCZDEDKEEESFIFRGBGRHRHUIEISITLILTLULVMTNLNOPLPTROSESISKUK")
)
_EMPTY_TARGETS: Final = frozenset({"empty", "no-results", "empty-results"})
_MISSING_PREFIXES: Final = ("missing", "notfound", "nonexistent")
_NO_CACHE_TOKENS: Final = ("cache-miss", "nocache", "uncached")
_DOWNLOAD_OPS: Final = frozenset({"instagram.post", "tiktok.video", "truthsocial.post"})
_AI_TRANSCRIPT_OPS: Final = frozenset({"instagram.media.transcript"})
_DUR_RE: Final = re.compile(r"(?:^|[?&/._-])dur=(\d+)|dur(\d+)s")
_ISO_TS: Final = "2026-12-15T10:00:00Z"
_ERRORS: Final[dict[ErrorKind, tuple[int, str, str]]] = {
    ErrorKind.AUTH_INVALID: (401, "unauthorized", "Invalid or missing API key."),
    ErrorKind.AUTH_REVOKED: (401, "unauthorized", "API key has been revoked."),
    ErrorKind.FORBIDDEN: (403, "forbidden", "Forbidden."),
    ErrorKind.BAD_REQUEST: (400, "bad_request", "Bad Request."),
    ErrorKind.RATE_LIMITED: (429, "rate_limited", "Too many requests."),
    ErrorKind.QUOTA_EXHAUSTED: (402, "insufficient_credits", "Insufficient credits."),
    ErrorKind.SERVER_ERROR: (500, "internal_error", "Internal server error."),
    ErrorKind.SERVICE_UNAVAILABLE: (503, "service_unavailable", "Service temporarily unavailable."),
}
_RouteSpec = tuple[str, Literal["GET", "POST"], str, str, str, bool, str, str]
_GroupFn = Callable[[str, Mapping[str, Any], str], dict[str, Any]]


def _obj(**kw: Any) -> dict[str, Any]:
    return kw


def _is_true(params: Mapping[str, Any], name: str) -> bool:
    val = params.get(name)
    return val is True or (isinstance(val, str) and val.strip().lower() in {"true", "1"})


def _str(params: Mapping[str, Any], name: str, default: str = "") -> str:
    val: object = params.get(name)
    if isinstance(val, str):
        stripped = val.strip()
        return stripped if stripped else default
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return str(val)
    return default


def _no_cache(target: str) -> bool:
    low = target.lower()
    return any(tok in low for tok in _NO_CACHE_TOKENS)


def _is_empty_ig(target: str) -> bool:
    low = target.lower()
    return "empty" in low or "no-comments" in low


def _logged_credits(raw_body: str | None) -> int:
    try:
        data = json.loads(raw_body or "")
    except json.JSONDecodeError:
        return 0
    val = data.get("credits_charged") if isinstance(data, dict) else None
    return val if isinstance(val, int) and not isinstance(val, bool) else 0


def _cache_key(op: str, target: str, params: Mapping[str, Any]) -> str:
    parts = [f"{k}={v}" for k in ("after", "cursor", "language") if (v := _str(params, k))]
    if _is_true(params, "get_transcript"):
        parts.append("get_transcript=1")
    return f"cache:{op}:{target}:{':'.join(parts)}" if parts else f"cache:{op}:{target}"


def _iso_ms(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _slug(url: str, fallback: str = "acme") -> str:
    segs = [s for s in urlsplit(url).path.split("/") if s]
    return segs[-1] if segs else fallback


def _handle_from(p: Mapping[str, Any], fallback: str = "synth") -> str:
    return (_str(p, "handle") or _str(p, "user_id") or _slug(_str(p, "url"), fallback)).lstrip("@")


def _synth_luhn_id(*parts: object, length: int = 18) -> str:
    body = f"99{str(int(content.hex_id(16, *parts), 16)).zfill(length - 3)[: length - 3]}"
    tot = sum((d := int(c) * (2 - i % 2)) - 9 * (d > 9) for i, c in enumerate(reversed(body)))
    return f"{body}{(10 - tot % 10) % 10}"


def _x_tweet_obj(
    handle: str, note: str, *, seed: str, views: str = "4200", with_source: bool = False
) -> dict[str, Any]:
    tid = _synth_luhn_id("x", handle, seed, length=19)
    leg = _obj(id_str=tid, full_text=f"Truncated @{handle}...", favorite_count=90)
    leg.update(created_at="Tue Dec 15 12:00:00 +0000 2026", retweet_count=12, reply_count=4)
    leg.update(quote_count=2, bookmark_count=15)
    usr = _obj(core=_obj(screen_name=handle, name=f"{handle.title()} Official"))
    out = _obj(rest_id=tid, url=f"https://x.com/{handle}/status/{tid}", legacy=leg)
    out.update(views=_obj(count=views, state="EnabledWithCount"))
    out.update(core=_obj(user_results=_obj(result=usr)))
    out["note_tweet"] = _obj(note_tweet_results=_obj(result=_obj(text=note)))
    if with_source:
        out["source"] = '<a href="https://mobile.twitter.com" rel="nofollow">Twitter Web App</a>'
    return out


def _tt_vid_item(handle: str, desc: str, *, seed: str) -> dict[str, Any]:
    vid = _synth_luhn_id("tt", handle, seed, length=19)
    it = _obj(aweme_id=vid, id=vid, desc=desc, create_time_utc=_ISO_TS)
    it.update(url=f"https://www.tiktok.com/@{handle}/video/{vid}")
    it.update(author=_obj(unique_id=handle, nickname=f"{handle.title()} TT"))
    it.update(statistics=_obj(play_count=15000, digg_count=800, comment_count=20))
    return it


def _cdn(prefix: str, name: str, ext: str = "jpg") -> str:
    return f"https://cdn.example.invalid/{prefix}/{name}.{ext}"


def _p2(params: Mapping[str, Any], key: str = "cursor") -> bool:
    cur = _str(params, key)
    return bool(cur) and (
        ":p2" in cur or cur.endswith("_p2") or cur in {"2", "10", "20", "30", "end", "terminal"}
    )


def _cur(op: str, target: str, page2: bool, prefix: str = "cur") -> str | None:
    return None if page2 else f"{prefix}:{op}:{content.hex_id(8, op, target)}:p2"


def _rem(store: MockStore, account_id: str) -> int:
    val = store.account(_PROVIDER, account_id).remaining
    return 0 if val is None else int(val)


def _phrase(status: int, fallback: str) -> str:
    try:
        return HTTPStatus(status).phrase
    except ValueError:
        return fallback


def _read_params(
    ctx: OperationContext, method: Literal["GET", "POST"]
) -> dict[str, Any] | MockResponse:
    merged: dict[str, Any] = dict(ctx.request.query_params)
    if method == "POST" and ctx.raw_body.strip():
        try:
            body = ctx.json()
        except json.JSONDecodeError:
            return ctx.error(ErrorKind.BAD_REQUEST, message="Invalid JSON request body.")
        if not isinstance(body, dict):
            return ctx.error(ErrorKind.BAD_REQUEST, message="Request body must be a JSON object.")
        merged.update(body)
    return merged


def _validate_google_page(ctx: OperationContext, params: Mapping[str, Any]) -> MockResponse | None:
    raw = params.get("page")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    msg = "Invalid 'page' param; must be 1..11."
    if isinstance(raw, bool):
        return ctx.error(ErrorKind.BAD_REQUEST, message=msg)
    try:
        page = int(raw)
    except (TypeError, ValueError):
        return ctx.error(ErrorKind.BAD_REQUEST, message=msg)
    return None if 1 <= page <= 11 else ctx.error(ErrorKind.BAD_REQUEST, message=msg)


def _validate_tiktok_adlibrary(
    ctx: OperationContext, params: Mapping[str, Any]
) -> MockResponse | None:
    has_query = bool(_str(params, "query"))
    has_adv = bool(_str(params, "advertiser_name"))
    if has_query == has_adv:
        msg = "You must provide either 'query' or 'advertiser_name', but not both."
        return ctx.error(ErrorKind.BAD_REQUEST, message=msg)
    region = _str(params, "region")
    if not region or region.lower() == "all":
        return None
    codes = [part.strip().upper() for part in region.split(",")]
    if not codes or any(code not in _EU_AD_REGIONS for code in codes):
        msg = "'region' must be 'all' or comma-separated TikTok public Ads Library country codes."
        return ctx.error(ErrorKind.BAD_REQUEST, message=msg)
    return None


def _validate_route(
    ctx: OperationContext, spec: _RouteSpec, params: Mapping[str, Any]
) -> MockResponse | None:
    name, _, _, req_csv, any_csv, cacheable, _, _ = spec
    for field in (f for f in req_csv.split(",") if f):
        if not _str(params, field):
            return ctx.error(ErrorKind.BAD_REQUEST, message=f"You must provide a '{field}' param")
    any_fields = [f for f in any_csv.split(",") if f]
    if any_fields and not any(_str(params, f) for f in any_fields):
        return ctx.error(
            ErrorKind.BAD_REQUEST, message=f"You must provide {' or '.join(any_fields)}"
        )
    if cacheable and (age := _str(params, "cache_max_age")) and age not in _CACHE_BUCKETS:
        msg = "Invalid 'cache_max_age'; use 1d, 3d, 7d, 14d, or 30d."
        return ctx.error(ErrorKind.BAD_REQUEST, message=msg)
    if name in {"google.search", "instagram.reels.search"}:
        return _validate_google_page(ctx, params)
    if name == "tiktok.ad_library.search":
        return _validate_tiktok_adlibrary(ctx, params)
    return None


def _target_key(spec: _RouteSpec, params: Mapping[str, Any]) -> str:
    fields = (
        *spec[3].split(","),
        *spec[4].split(","),
        "query",
        "advertiser_name",
        "url",
        "handle",
        "subreddit",
    )
    for field in fields:
        if field and (val := _str(params, field)):
            is_url = val.startswith(("http://", "https://"))
            return content.normalize_url(val) if is_url else content.normalize_query(val)
    return spec[0]


def _transcript_minutes(params: Mapping[str, Any]) -> int:
    url = _str(params, "url")
    qs = parse_qs(urlsplit(url).query)
    if "dur" in qs and qs["dur"] and qs["dur"][0].isdigit():
        secs = max(1, int(qs["dur"][0]))
    elif match := _DUR_RE.search(url):
        secs = max(1, int(match.group(1) or match.group(2)))
    else:
        secs = 60
    return max(1, math.ceil(secs / 60))


def _price_spec(op: str, params: Mapping[str, Any], target: str) -> tuple[str | None, int]:
    if op == "tiktok.user.audience":
        return "tiktok.audience", 1
    if op == "google.company.ads" and _is_true(params, "get_ad_details"):
        return "google.company_ads.details", 1
    if op == "instagram.post.comments":
        if _is_empty_ig(target):
            return None, 0
        if _is_true(params, "include_replies"):
            return "instagram.comments.replies", 1
    if op in _DOWNLOAD_OPS and _is_true(params, "download_media"):
        return "media_download", 1
    if op in _AI_TRANSCRIPT_OPS and _is_true(params, "allow_long_transcription"):
        return "ai_transcript.minute", _transcript_minutes(params)
    return "request", 1


# ------------------------------------------------------------ synthetic shapes


def _b_google(kind: str, p: Mapping[str, Any], t: str) -> dict[str, Any]:
    if kind == "search":
        page = int(_str(p, "page", "1"))
        if t.lower() in _EMPTY_TARGETS:
            return _obj(results=[], next_page=None)
        hits = content.search_hits(f"{t} p{page}", 3)
        items = [_obj(title=h.title, url=h.url, description=h.snippet) for h in hits]
        return _obj(results=items, next_page=None if page >= 11 else page + 1)
    hid = content.hex_id(8, "g", kind, t)
    if kind == "ad":
        d = _obj(advertiserId=f"AR{hid}", creativeId=f"CR{hid}", url=_str(p, "url"))
        d.update(format="IMAGE", lastShown="2026-12-15")
        return d
    p2, det = _p2(p), _is_true(p, "get_ad_details")
    ads = []
    for i in (1, 2):
        ad = _obj(advertiserId=f"AR{hid}{i}", creativeId=f"CR{hid}{p2}{i}", format="TEXT")
        ad.update(adUrl=f"https://adstransparency.google.com/ad/{hid}/{i}")
        ad.update(advertiserName=f"Synth Advertiser {i}", imageUrl=_cdn("ads", f"{hid}-{i}", "png"))
        ad.update(firstShown="2026-10-01", lastShown="2026-12-15")
        if det:
            ad.update(regions=["US"], variations=[_obj(headline=f"Promo {i}")])
        ads.append(ad)
    return _obj(ads=ads, cursor=_cur("google.ads", t, p2), number_of_ads_estimate=42)


def _b_linkedin(kind: str, p: Mapping[str, Any], t: str) -> dict[str, Any]:
    hid, p2 = content.hex_id(8, "li", kind, t), _p2(p)
    pg = 2 if p2 else 1
    if kind == "company":
        slug, url = _slug(_str(p, "url"), "acme-corp"), _str(p, "url")
        d = _obj(id=hid, name=slug.replace("-", " ").title(), url=url, handle=slug, followers=12400)
        d.update(description=f"Synthetic LinkedIn {slug}.", employeeCount=240, industry="Software")
        d.update(website=f"https://{slug}.example.com", size="201-500", founded=2019)
        d.update(headquarters="San Francisco, CA", type="Private", specialties=["Developer Tools"])
        d.update(location=_obj(city="San Francisco", state="CA", country="US"), funding=_obj())
        d.update(logo=_cdn("li", slug, "png"), coverImage=_cdn("li", f"{slug}-c", "png"))
        post = _obj(id="1", url=f"https://www.linkedin.com/posts/{slug}_1", text="Update.")
        post["datePublished"] = "2026-12-10"
        d.update(slogan="Build faster", posts=[post], paginationToken=f"li:{hid}:p2")
        d["similarPages"] = [_obj(name="PeerCo", link="https://www.linkedin.com/company/peerco")]
        d["employees"] = [_obj(name="Alex Dev", title="CTO", link="https://www.linkedin.com/in/ad")]
        return d
    if kind == "profile":
        slug = _slug(_str(p, "url"), "alex-dev")
        d = _obj(id=hid, name=slug.replace("-", " ").title(), handle=slug, url=_str(p, "url"))
        d.update(headline="Principal Engineer", followers=4200)
        exp = _obj(name="SynthCorp", location="Austin, TX", member=_obj(startDate=2023))
        edu = _obj(name="State Tech", member=_obj(startDate=2016, endDate=2020))
        rp = _obj(title=f"Update by {slug}.", link=f"https://www.linkedin.com/posts/{slug}_1")
        art = _obj(headline="Scaling Systems", datePublished="2026-11-20T12:00:00Z")
        d.update(experience=[exp], education=[edu], recentPosts=[rp], articles=[art])
        return d
    if kind == "jobs":
        co = _obj(name="Acme Labs", url="https://www.linkedin.com/company/acme", logo="")
        loc = _str(p, "location", "Remote")
        jobs = []
        for i in (1, 2):
            j = _obj(id=f"job-{pg}-{i}-{hid[:5]}", company=co, location=loc)
            j.update(url=f"https://www.linkedin.com/jobs/view/{pg}{i}01", date_posted="2026-12-15")
            j.update(title=f"{t.title()} Engineer {pg}.{i}", posted_time_ago="2 days ago")
            jobs.append(j)
        return _obj(jobs=jobs, cursor=None if p2 else "10")
    author = _obj(name="Jordan Kim", url="https://www.linkedin.com/in/jordan-kim", image="")
    posts = []
    for i in (1, 2):
        pt = _obj(activityUrn=f"urn:li:activity:{hid}{pg}{i}", author=author, likeCount=18 * i)
        pt.update(contentUrn=f"urn:li:ugcPost:{hid}{pg}{i}", datePublished="2026-12-15")
        pt.update(url=f"https://www.linkedin.com/posts/acme_{pg}_{i}", media=None, images=[])
        pt.update(image=None, description=f"Synthetic {t} p{pg} #{i}.", comments=[], commentCount=i)
        posts.append(pt)
    return _obj(query=_str(p, "query"), posts=posts, cursor=None if p2 else "2")


def _reddit_post(sub: str, seed: str, i: int, *, search: bool) -> dict[str, Any]:
    pid = content.hex_id(7, seed, i)
    link = f"/r/{sub}/comments/{pid}/synthetic_{i}/"
    d = _obj(id=pid, author=f"dev_{i}", author_fullname=f"t2_{pid}", subreddit=sub, downs=0)
    d.update(title=f"Synthetic {sub} #{i}: {seed}", link_flair_text="Discussion", name=f"t3_{pid}")
    d.update(selftext=f"Body {seed} #{i}.", selftext_html=f"<p>{seed}</p>", ups=45 * i)
    d.update(upvote_ratio=None if search else 0.94, score=45 * i, num_comments=6 * i)
    d.update(
        total_awards_received=None if search else 0, created=1797300000, created_utc=1797300000
    )
    d.update(created_at_iso="2026-12-15T00:00:00.000Z", permalink=link, is_video=False)
    d.update(url=f"https://www.reddit.com{link}", subreddit_subscribers=125000, over_18=False)
    d.update(spoiler=False, domain=f"self.{sub}")
    if search:
        d.update(post_id=pid, thumbnail=None, thumbnail_blurred=False, position=i)
    return d


def _b_reddit(kind: str, p: Mapping[str, Any], t: str) -> dict[str, Any]:
    if kind in {"subreddit", "search"}:
        p2 = _p2(p, "after")
        pg, sub = (2 if p2 else 1), _str(p, "subreddit", "programming")
        posts = [_reddit_post(sub, f"{t}-p{pg}", i, search=kind == "search") for i in (1, 2)]
        return _obj(posts=posts, after=_cur(f"reddit.{kind}", t, p2, prefix="t3"))
    if kind == "post":
        segs = [s for s in urlsplit(_str(p, "url")).path.split("/") if s]
        sub = segs[1] if len(segs) >= 2 and segs[0].lower() == "r" else "programming"
        return _reddit_post(sub, t, 1, search=False)
    p2 = _p2(p)
    pg, no_more = (2 if p2 else 1), _obj(has_more=False)
    nested = _obj(id=f"r_{pg}_1", author="u_reply_1", body=f"Nested reply to {pg}.1", score=4)
    nested.update(created_utc=1797300200, replies=_obj(items=[], more=no_more))
    cm = [
        _obj(id=f"c_{pg}_{i}", author=f"u_{i}", body=f"Comment {pg}.{i}", score=10) for i in (1, 2)
    ]
    cm[0].update(created_utc=1797300100, replies=_obj(items=[nested], more=no_more))
    cm[1].update(created_utc=1797300100, replies=_obj(items=[], more=no_more))
    post = _reddit_post("programming", t, 1, search=False)
    more = _obj(has_more=not p2, cursor=_cur("reddit.comments", t, p2))
    return _obj(post=post, comments=cm, more=more)


def _b_instagram(kind: str, p: Mapping[str, Any], t: str) -> dict[str, Any]:
    hid, p2 = content.hex_id(10, "ig", kind, t), _p2(p)
    if kind == "profile":
        h = _str(p, "handle")
        u = _obj(id=hid, username=h, full_name=f"{h.title()} Studio", biography=f"IG @{h}.")
        u.update(bio_links=[], external_url=f"https://{h}.example.com", fbid=f"178{hid[:8]}")
        u.update(edge_followed_by=_obj(count=15400), edge_follow=_obj(count=320))
        u.update(edge_owner_to_timeline_media=_obj(count=88))
        u.update(is_verified=True, is_private=False, highlight_reel_count=4)
        return _obj(data=_obj(user=u), status="ok")
    if kind == "post":
        m = _obj(id=hid, shortcode=hid[:8], url=_str(p, "url"), video_play_count=9000)
        m.update(comment_count=18, edge_media_preview_like=_obj(count=321))
        m.update(owner=_obj(username="synth_ig", full_name="Synth IG"))
        m["edge_media_to_caption"] = _obj(edges=[_obj(node=_obj(text=f"IG post {hid[:6]}"))])
        out = _obj(data=_obj(xdt_shortcode_media=m))
        if _is_true(p, "download_media"):
            out["downloaded_media_url"] = _cdn("ig", hid, "mp4")
        return out
    if kind == "comments":
        if _is_empty_ig(t):
            return _obj(comment_count=0, comments=[], cursor=None)
        rep = [_obj(id=f"r_{hid[:4]}", text="Reply")] if _is_true(p, "include_replies") else []
        cm = [_obj(id=f"cm_{hid[:5]}_{i}", text=f"Comment {i}", replies=rep) for i in (1, 2)]
        for item in cm:
            item.update(created_at=1797300000, comment_like_count=4, child_comment_count=len(rep))
        return _obj(comment_count=len(cm), comments=cm, cursor=_cur("ig.comments", t, p2))
    if kind == "transcript":
        return _obj(url=_str(p, "url"), transcripts=[_obj(id=hid, text="Synthetic transcript.")])
    profs = []
    for i in (1, 2):
        pr = _obj(id=f"igp_{i}_{hid[:5]}", username=f"synth_{i}", full_name=f"{t.title()} {i}")
        pr.update(
            biography=f"Synthetic {t}.", bio_links=[], external_url=f"https://example.com/{i}"
        )
        pr.update(
            is_private=False, is_verified=i == 1, follower_count=5000 * i, following_count=120
        )
        pr.update(media_count=40, profile_pic_url=_cdn("ig", f"p{i}"), matched_from="username")
        pr.update(url=f"https://www.instagram.com/synth_{i}/", google_title=None)
        pr.update(google_description=None)
        profs.append(pr)
    return _obj(
        query=_str(p, "query"), source="instagram", profiles=profs, cursor=_cur("ig.p", t, p2)
    )


def _b_threads_yt(kind: str, p: Mapping[str, Any], t: str) -> dict[str, Any]:
    hid = content.hex_id(11, "ty", kind, t)
    if kind == "th_profile":
        h = _str(p, "handle")
        pic = _cdn("th", h)
        d = _obj(pk=hid, username=h, full_name=f"{h.title()} Threads", biography=f"Synthetic @{h}.")
        d.update(
            follower_count=8200, is_verified=True, text_post_app_is_private=False, bio_links=[]
        )
        d.update(
            profile_pic_url=pic, hd_profile_pic_versions=[_obj(height=320, width=320, url=pic)]
        )
        return d
    if kind == "th_search":
        posts = []
        for i in (1, 2):
            code = f"c{hid[:5]}{i}"
            pt = _obj(id=f"th_{hid[:6]}_{i}", pk=f"{hid[:6]}{i}", code=code, media_type=19)
            pt.update(permalink=f"https://www.threads.net/@synth_{i}/post/{code}")
            pt.update(user=_obj(username=f"synth_{i}"), caption=_obj(text=f"Threads {t} #{i}"))
            posts.append(pt)
        return _obj(posts=posts)
    if kind == "yt_channel":
        h = (_str(p, "handle") or _slug(_str(p, "url"), "synthchannel")).lstrip("@")
        d = _obj(channelId=_str(p, "channelId", f"UC{hid}"), handle=f"@{h}", isVerified=True)
        d.update(channel=f"https://www.youtube.com/@{h}", name=f"{h.title()} Channel")
        d.update(description=f"Synthetic YT {h}.", subscriberCount=95000, videoCount=140)
        d.update(subscriberCountText="95K subscribers", videoCountText="140 videos", country="US")
        d.update(viewCount=4200000, viewCountText="4,200,000 views", joinedDateText="Joined 2021")
        d.update(tags=None, email=None, links=[f"https://{h}.example.com"], isFamilySafe=True)
        return d
    if kind == "yt_video":
        d = _obj(id=hid, url=_str(p, "url"), type="video", title=f"Video {hid[:6]}")
        d.update(description="Synthetic video.", viewCountInt=12500, likeCountInt=640)
        return d
    if kind == "yt_transcript":
        s1 = _obj(text="Synthetic intro.", startMs="0", endMs="2500", startTimeText="0:00")
        s2 = _obj(text="Key takeaways.", startMs="2500", endMs="6000", startTimeText="0:02")
        d = _obj(type="video", url=_str(p, "url"), videoId=hid, language=_str(p, "language", "en"))
        d.update(transcript=[s1, s2], transcript_only_text="Synthetic intro. Key takeaways.")
        d.update(captionTracks=[_obj(languageCode="en", isTranslatable=True, vssId=".en")])
        return d
    p2 = _p2(p, "continuationToken")
    ch = _obj(id=f"UC{hid[:8]}", title="Synth Academy", handle="synthacademy")
    vids = []
    for i in (1, 2):
        vid = f"{hid[:9]}{i}"
        v = _obj(type="video", id=vid, title=f"{t.title()} Tutorial {i}", channel=ch)
        v.update(url=f"https://www.youtube.com/watch?v={vid}", thumbnail=_cdn("yt", vid))
        v.update(viewCountText="12K views", viewCountInt=12000 * i, publishedTimeText="2 days ago")
        v.update(lengthText="8:15", lengthSeconds=495, badges=[])
        vids.append(v)
    tok = _cur("yt.search", t, p2, prefix="cont")
    d = _obj(videos=vids, channels=[], playlists=[], shorts=[], shelves=[], lives=[])
    d["continuationToken"] = tok
    return d


def _b_facebook(kind: str, p: Mapping[str, Any], t: str) -> dict[str, Any]:
    hid, p2 = content.hex_id(10, "fb", kind, t), _p2(p)
    pg = 2 if p2 else 1
    if kind == "profile":
        slug = _slug(_str(p, "url"), "acme-page")
        d = _obj(id=hid, name=slug.replace("-", " ").title(), url=_str(p, "url"), gender="NEUTER")
        d.update(adLibrary=_obj(adStatus="ACTIVE", pageId=hid), creationDate="January 1, 2020")
        d.update(isBusinessPageActive=True, pageIntro=f"Synthetic FB {slug}.", category="Tech")
        d.update(links=[f"https://{slug}.example.com"], website=f"https://{slug}.example.com")
        d.update(rating="4.8", ratingCount=None, likeCount=8900, talkingAboutCount=340)
        d.update(followerCount=9400, profilePicLarge=_cdn("fb", f"{slug}-l"))
        d.update(profilePicMedium=_cdn("fb", f"{slug}-m"), profilePicSmall=_cdn("fb", f"{slug}-s"))
        d.update(coverPhoto=_obj(photo=_obj(id=f"p{hid}")), profilePhoto=_obj(id=f"a{hid}"))
        return d
    if kind == "events":
        evs = []
        for i in (1, 2):
            eu = f"https://www.facebook.com/events/{hid[:6]}{i}"
            ev = _obj(id=f"ev_{hid[:6]}_{i}", name=f"{t.title()} Summit {i}", type="Event", url=eu)
            ev.update(event_url=eu, day_time_sentence="Sat Dec 26 10:00 AM", is_online=False)
            ev.update(event_place=_obj(name="Civic Hall"), is_past=False, event_kind="PUBLIC")
            ev.update(start_timestamp=1798279200, social_context=_obj(text="120 going"))
            evs.append(ev)
        return _obj(events=evs, cursor=_cur("fb.events", t, p2))
    if kind == "mkt_loc":
        loc = _obj(name=f"{t.title()}, CA", subtitle="United States", multi_line_address=[])
        loc.update(page_id=hid, latitude=37.7749, longitude=-122.4194, city=t.title())
        loc["postal_code"] = "94105"
        return _obj(locations=[loc])
    if kind == "mkt_search":
        ls = []
        for i in (1, 2):
            it = _obj(id=f"mk_{hid[:6]}_{i}", title=f"Synthetic Listing {i}", category_id="tech")
            it.update(url=f"https://www.facebook.com/marketplace/item/{hid[:6]}{i}")
            it.update(creation_time=1797300000, listing_date_text="2 days ago")
            it.update(price=_obj(amount=f"{50 * i}.00", currency="USD"), location=_obj(city="SF"))
            it.update(primary_photo=_obj(url=_cdn("fb", f"mk{i}")))
            ls.append(it)
        return _obj(listings=ls, cursor=_cur("fb.mkt", t, p2), has_next_page=not p2)
    ads = []
    c1 = _obj(title=f"Synth Kit {pg}", body=_obj(text="Save 20%."))
    s1 = _obj(title="{{product.name}}", body=_obj(text=f"Get {{{{product.name}}}} {t}."))
    s1["cards"] = [c1, _obj(title="Pack", body="Free shipping.")]
    s2 = _obj(title=f"Ad {pg}.2", body=_obj(text=f"Campaign {t}."))
    for i, snap in ((1, s1), (2, s2)):
        aid = _synth_luhn_id("fb", kind, t, pg, i, length=16)
        ad = _obj(ad_archive_id=aid, collation_count=1, collation_id=f"c_{i}", snapshot=snap)
        ad.update(url=f"https://www.facebook.com/ads/library/?id={aid}")
        ad.update(is_active=True, page_id=f"pg_{hid[:6]}", page_is_deleted=False, currency="USD")
        ad.update(page_name=f"Acme Advertiser {i}", start_date=1797000000, end_date=1797400000)
        ad.update(publisher_platform=["FACEBOOK"], categories=["UNKNOWN"], reach_estimate=None)
        ad["spend"] = None
        ads.append(ad)
    cur = _cur(f"fb.{kind}", t, p2)
    if kind == "company_ads":
        return _obj(results=ads, cursor=cur)
    return _obj(searchResults=ads, searchResultsCount=24, cursor=cur)


def _b_fb_item(kind: str, p: Mapping[str, Any], t: str) -> dict[str, Any]:
    hid = content.hex_id(10, "fb", kind, t)
    url = _str(p, "url")
    if kind == "post":
        d = _obj(post_id=hid, url=url, author=_obj(id=f"u_{hid[:6]}", name="Acme Page"))
        d.update(description=f"Synthetic FB post {hid[:6]}.", feedback_id=f"fbk_{hid[:6]}")
        d.update(like_count=320, comment_count=18, share_count=9, view_count=4100)
        d.update(creation_time=1797300000)
        if _is_true(p, "get_transcript"):
            d["transcript"] = "Synthetic FB post transcript."
        return d
    if kind == "mkt_item":
        item_id = _str(p, "id") or _slug(url, hid[:8])
        d = _obj(id=item_id, title=f"Synthetic Item {item_id}", url=url, is_sold=False)
        d.update(description=f"Synthetic FB Marketplace listing {item_id}.")
        d.update(price=_obj(amount="125.00", currency="USD"), location_text="San Francisco, CA")
        d.update(availability_text="In stock", listing_date_text="2 days ago")
        return d
    qs_id = parse_qs(urlsplit(url).query).get("id", [""])[0].strip()
    ad_id = _str(p, "id") or qs_id or hid
    d = _obj(adArchiveID=ad_id, url=url, pageID=f"pg_{hid[:6]}", pageName="Acme Advertiser")
    d.update(isActive=True, startDateString="2026-12-01", endDateString="2026-12-20")
    d.update(
        publisherPlatform=["FACEBOOK"],
        snapshot=_obj(title=f"Ad {ad_id}", body=_obj(text=f"Promo {ad_id}.")),
    )
    if _is_true(p, "get_transcript"):
        d["transcript"] = "Synthetic FB ad transcript."
    return d


def _b_creators(kind: str, p: Mapping[str, Any], t: str) -> dict[str, Any]:
    hid, p2 = content.hex_id(8, kind, t), _p2(p)
    if kind == "pin_search":
        pg, pins = (2 if p2 else 1), []
        for i, dom in ((1, "Uploaded by user"), (2, "example.com")):
            pid = _synth_luhn_id("pin", t, pg, i, length=18)
            pn = _obj(node_id=f"pn_{hid}_{pg}_{i}", id=pid, title=f"{t.title()} Idea {pg}.{i}")
            pn.update(url=f"https://www.pinterest.com/pin/{pid}/", grid_title=f"Idea {pg}.{i}")
            pn.update(description=f"Synthetic pin {pg}.{i}.", is_promoted=False, domain=dom)
            img = _cdn("pin", f"thumb-{hid[:6]}-{pg}-{i}")
            pn.update(created_at="2026-12-14", images=_obj(orig=_obj(url=img)))
            pinner = _obj(username=f"pinner_{i}", fullName=f"Synth Pinner {i}")
            pn.update(board=_obj(name="Design"), pinner=pinner)
            pins.append(pn)
        return _obj(pins=pins, cursor=_cur("pin.search", t, p2))
    if kind == "pin_item":
        pid = _synth_luhn_id("pini", t, length=18)
        pin = _obj(entityId=pid, description=f"Synthetic pin {hid}.", url=_str(p, "url"))
        pin.update(
            pinner=_obj(entityId=f"u_{hid}", username="synth_pinner", fullName="Synth Pinner"),
            imageSpec_orig=_obj(url=_cdn("pin", hid)),
        )
        pin.update(id="YmFzZTY0", title=f"Synth Pin {hid[:5]}", board=_obj(name="Synth UI"))
        pin.update(link="https://synth.example/guide")
        pin["aggregatedPinData"] = _obj(aggregatedStats=_obj(saves=240))
        return pin
    if kind == "twitch":
        h = _str(p, "handle")
        d = _obj(id=hid, handle=h, displayName=h.title(), isLive=False, currentViewersCount=None)
        d.update(stream=_obj(), description=f"Synthetic Twitch {h}.", followers=42000)
        d.update(lastBroadcast=_obj(startedAt="2026-12-15T18:00:00Z", title=f"Live {h}"))
        d.update(profileImageURL=_cdn("tw", h, "png"), bannerImageURL=_cdn("tw", f"{h}-b", "png"))
        d.update(isPartner=True, allVideos=[], featuredClips=[], similarStreamers=[])
        return d
    if kind == "spotify":
        td = {"__typename": "Track", "id": f"top_{hid}", "uri": f"spotify:track:top_{hid}"}
        td.update(name=t.title(), artists=[_obj(profile=_obj(name="Synth Band"))])
        td.update(albumOfTrack=_obj(name="Neon"), duration=_obj(totalMilliseconds=239700))
        ow = {"__typename": "User", "name": "Synth Curator", "username": "synth_curator"}
        pld = {"__typename": "Playlist", "name": f"{t.title()} Mix", "description": ""}
        pld.update(
            uri=f"spotify:playlist:pl_{hid}",
            ownerV2={"__typename": "UserResponseWrapper", "data": ow},
        )
        pl_sec = _obj(
            sectionType="PLAYLISTS", items=[{"__typename": "PlaylistResponseWrapper", "data": pld}]
        )
        d = _obj(albumsV2=[{"id": f"alb_{hid}", "__typename": "Album", "name": t.title()}])
        d.update(artists=[{"id": f"art_{hid}", "__typename": "Artist", "profile": _obj(name=t)}])
        d.update(tracksV2=[{"id": f"trk_{hid}", "__typename": "Track", "name": f"{t} Theme"}])
        d.update(audiobooks=[], chipOrder=[_obj(typeName="TRACK")], episodes=[], genres=[])
        d.update(playlists=[], podcasts=[], topResultsV2=[td, pl_sec], users=[])
        return d
    if kind == "spotify_track":
        tid = _str(p, "id") or _slug(_str(p, "url"), hid)
        d = {"__typename": "Track", "id": tid, "name": f"Synthetic Track {tid[:6]}"}
        d.update(uri=f"spotify:track:{tid}", duration=_obj(totalMilliseconds=239700))
        d.update(firstArtist=[_obj(profile=_obj(name="Synth Artist"))])
        d.update(albumOfTrack=_obj(name="Synth Album"), playcount="1250000", popularity=78)
        return d
    if kind == "snapchat":
        h = _str(p, "handle")
        up = _obj(username=h, title=h.title(), bio=f"@{h}.", profilePictureUrl=_cdn("sc", h))
        up["websiteUrl"] = f"https://{h}.example.com"
        d = _obj(userProfile=up, story=None, curatedHighlights=[], spotlightHighlights=[])
        d["spotlightStoryMetadata"] = []
        return d
    h = _str(p, "handle")
    d = _obj(handle=h, name=f"{h.title()} Updates", description=f"Synthetic Telegram @{h}.")
    d.update(url=f"https://t.me/{h}", avatar_url=_cdn("tg", h), is_verified=True)
    d.update(subscriber_count=31000, subscriber_count_text="31K subscribers", member_count=None)
    d.update(
        member_count_text=None, photo_count=120, video_count=24, file_count=None, link_count=48
    )
    return d


def _b_misc(kind: str, p: Mapping[str, Any], t: str) -> dict[str, Any]:
    hid, p2 = content.hex_id(9, kind, t), _p2(p)
    if kind == "amazon":
        pg = 2 if (p2 := _p2(p, "pageToken")) else 1
        slug, b = _slug(_str(p, "url"), "synth-shop"), "https://www.amazon.com"
        d = _obj(avatar=_cdn("amz", slug), isTopCreator=True, name=f"{slug.title()} Storefront")
        d.update(description=f"Synthetic shop {slug}.", socials=[])
        d.update(videos=[_obj(id=f"av{pg}", title="Demo Video", url=f"{b}/vdp/{hid[:6]}{pg}")])
        d.update(lists=[_obj(id=f"al{pg}", title="Desk Setup", url=f"{b}/shop/{slug}/l{pg}")])
        d.update(curations=[_obj(id=f"ac{pg}", title="Studio Gear", url=f"{b}/shop/{slug}/c{pg}")])
        d.update(trendingPicks=[_obj(id=f"at{pg}", title="Top Mic", url=f"{b}/dp/B0{hid[:6]}{pg}")])
        d["pageToken"] = _cur("amz.shop", t, p2)
        return d
    if kind == "linktree":
        slug = _slug(_str(p, "url"), "synthcreator")
        lnk = _obj(id=1, type="CLASSIC", title="Site", url=f"https://{slug}.example.com")
        d = _obj(id=int(hid[:6], 16), username=slug, profilePictureUrl=_cdn("lt", slug))
        d.update(description=f"Synthetic Linktree {slug}.", verticals=["tech"], links=[lnk])
        return d
    if kind == "truthsocial":
        plain, tid = f"Synthetic Truth Social {hid}.", _synth_luhn_id("ts", t, length=18)
        d = _obj(id=tid, url=_str(p, "url"), text=plain, content=f"<p>{plain}</p>")
        d["account"] = _obj(acct="synth_ts", display_name="Synth Truth")
        if _is_true(p, "download_media"):
            d["downloaded_media_url"] = _cdn("ts", hid, "mp4")
        return d
    if kind == "x_profile":
        h = _str(p, "handle")
        leg = _obj(name=f"{h.title()} Official", screen_name=h, followers_count=18200)
        leg.update(description=f"Synthetic X @{h}.", friends_count=210, statuses_count=1450)
        d = {"__typename": "User", "id": f"VXNlcjo{hid}", "rest_id": str(int(hid[:8], 16))}
        d.update(core=_obj(name=f"{h.title()} Official", screen_name=h), is_blue_verified=True)
        d.update(avatar=_obj(image_url=_cdn("x", h)), legacy=leg, location=_obj(location="Global"))
        d.update(privacy=_obj(protected=False), affiliates_highlighted_label=_obj())
        return d
    if kind == "x_tweet":
        m = re.search(r"/([^/]+)/status/", _str(p, "url"))
        h = m.group(1) if m else "synth_x"
        return _x_tweet_obj(h, f"Full synthetic X note tweet {hid}.", seed=t, with_source=True)
    return _b_tiktok(kind, p, t, hid, p2)


def _b_tiktok(kind: str, p: Mapping[str, Any], t: str, hid: str, p2: bool) -> dict[str, Any]:
    if kind == "tt_profile":
        h = _str(p, "handle") or _str(p, "user_id", "synth_creator")
        st = _obj(followerCount=64000, followingCount=140, heart=920000, videoCount=88)
        u = _obj(id=hid, uniqueId=h, nickname=h.title(), verified=True, privateAccount=False)
        return _obj(user=u, stats=st, statsV2={k: str(v) for k, v in st.items()}, itemList=[])
    if kind == "tt_video":
        vid = _synth_luhn_id("ttv", t, length=19)
        aw = _obj(aweme_id=vid, desc=f"Synthetic TikTok {hid}.", create_time_utc=_ISO_TS)
        aw.update(author=_obj(unique_id="synth_tt", nickname="Synth TT"))
        aw.update(statistics=_obj(play_count=48000, digg_count=850, comment_count=24))
        tr = "Transcript." if _is_true(p, "get_transcript") else None
        d = _obj(aweme_detail=aw, transcript=tr)
        if _is_true(p, "download_media"):
            d["download_media_urls"] = [_obj(type="video", cdn_url=_cdn("tt", hid, "mp4"))]
        return d
    if kind == "tt_audience":
        us = _obj(country="United States", countryCode="US", count=32000, percentage=50.0)
        gb = _obj(country="United Kingdom", countryCode="GB", count=16000, percentage=25.0)
        return _obj(audienceLocations=[us, gb])
    if kind == "tt_shop":
        prods = []
        for i in (1, 2):
            pr = _obj(product_id=f"prod_{hid}_{i}", title=f"Synth {t.title()} {i}")
            pr.update(product_label="Best Seller", image=_obj(url=_cdn("shop", f"{hid}{i}")))
            pr.update(
                product_price_info=_obj(sale_price_format=f"${19 * i}.99", currency_name="USD")
            )
            pr.update(
                rate_info=_obj(score=4.8, review_count=120 * i), sold_info=_obj(sold_count=450)
            )
            pr.update(seller_info=_obj(seller_id=f"s{i}", shop_name="Acme Shop"))
            pr.update(seo_url=_obj(canonical_url=f"https://shop.tiktok.com/product/{hid}{i}"))
            prods.append(pr)
        return _obj(query=_str(p, "query"), total_products=len(prods), products=prods)
    adv, reg = _str(p, "advertiser_name", "Acme"), _str(p, "region", "all")
    ads = [_obj(ad_id=f"ttad_{hid}_{i}", advertiser_name=adv, region=reg) for i in (1, 2)]
    return _obj(
        source="tiktok_public_ads_library",
        ads=ads,
        total=42,
        has_more=not p2,
        cursor=_cur("tt.ads", t, p2),
    )


def _b_ig_ext(kind: str, p: Mapping[str, Any], t: str, hid: str, p2: bool) -> dict[str, Any]:
    if kind == "ig_search":
        u = _obj(position=0, username=f"{hid[:6]}_ig", full_name=f"{t.title()} Official")
        u["url"] = f"https://www.instagram.com/{hid[:6]}_ig/"
        pl = _obj(position=1, id=hid, name=f"{t.title()} Hub", title=f"{t.title()} Hub")
        pl["url"] = f"https://www.instagram.com/explore/locations/{hid}/"
        return _obj(query=_str(p, "query"), users=[u], places=[pl], hashtags=[], keywords=[])
    page = int(_str(p, "page", "1")) if kind == "ig_reels" else (2 if p2 else 1)
    sc = f"SC{hid[:6]}{page}"
    item = _obj(id=f"ig_{sc}", shortcode=sc, url=f"https://www.instagram.com/reel/{sc}/")
    item.update(caption=f"Synthetic IG {t} #{page}", taken_at="2026-12-15T10:00:00Z")
    item.update(owner=_obj(username="synth_ig"), like_count=120)
    if kind == "ig_reels":
        return _obj(reels=[item], next_page=None if page >= 11 else page + 1)
    if kind == "ig_tag":
        return _obj(hashtag=_str(p, "hashtag"), posts=[item], cursor=None if p2 else "2")
    return _obj(query=_str(p, "query"), posts=[item], cursor=_cur("ig.pop", t, p2), has_more=not p2)


def _b_social_search(kind: str, p: Mapping[str, Any], t: str) -> dict[str, Any]:
    hid, p2 = content.hex_id(8, "ss", kind, t), _p2(p)
    if kind.startswith("ig_"):
        return _b_ig_ext(kind, p, t, hid, p2)
    if kind == "g_adv":
        adv = _obj(name=f"{t.title()} Ltd", advertiser_id=f"AR{hid}", region="US")
        adv["number_of_ads_estimate"] = 14
        return _obj(advertisers=[adv], websites=[_obj(domain=f"{hid[:6]}.example.com")])
    if kind == "li_ads":
        p2 = _p2(p, "paginationToken")
        ad = _obj(id=f"liad_{hid}", headline=f"{t.title()} Cloud", advertiser="Acme Inc")
        ad.update(description=f"Synthetic LinkedIn ad {t}.", adType="VIDEO")
        ad["url"] = f"https://www.linkedin.com/ad-library/detail/liad_{hid}"
        tok = _cur("li.ads", t, p2, prefix="ptok")
        return _obj(ads=[ad], paginationToken=tok, isLastPage=p2, totalAds=12)
    if kind == "rd_sub":
        sub, pg = _str(p, "subreddit", "python"), (2 if p2 else 1)
        post = _reddit_post(sub, f"{t}-p{pg}", 1, search=True)
        return _obj(posts=[post], comments=[], media=[], cursor=_cur("rd.sub", t, p2))
    if kind == "th_users":
        u = _obj(id=hid, pk=hid, username=f"th_{hid[:6]}", full_name=f"{t.title()} Threads")
        u["is_verified"] = True
        return _obj(users=[u])
    if kind == "fb_videos":
        v = _obj(id=f"fbv_{hid}", url=f"https://www.facebook.com/reel/{hid}/", title=f"{t} Clip")
        v.update(description=f"Synthetic FB video {t}.", author=_obj(name="Acme Video"))
        return _obj(
            query=_str(p, "query"), videos=[v], cursor=_cur("fb.vid", t, p2), has_more=not p2
        )
    if kind == "fb_companies":
        co = _obj(page_id=f"pg_{hid}", name=f"{t.title()} Co", category="Software", likes=5200)
        return _obj(searchResults=[co])
    note = f"Full synthetic X search note {t}."
    post = _x_tweet_obj("synth_x", note, seed=f"xs:{t}:{p2}", views="3200")
    return _obj(query=_str(p, "query"), posts=[post], cursor=None if p2 else "2")


def _b_tt_ext(kind: str, p: Mapping[str, Any], t: str, hid: str, p2: bool) -> dict[str, Any]:
    hm, c30 = (0, None) if p2 else (1, 30)
    if kind == "tt_users":
        pg = 2 if p2 else 1
        u = _obj(
            uid=f"{hid}_{pg}",
            unique_id=f"tt_{hid[:6]}_{pg}",
            nickname=f"{t.title()} TT {pg}",
            follower_count=8500,
        )
        u.update(aweme_count=45, custom_verify="Verified Creator")
        return _obj(users=[u], has_more=hm, cursor=c30)
    if kind == "tt_suggest":
        return _obj(suggestions=[_obj(text=f"{t} guide", position=0, language="en", score=0.92)])
    vid_item = _tt_vid_item("synth_tt", f"Synthetic TikTok {t}", seed=f"{kind}:{t}:{p2}")
    if kind == "tt_kw":
        return _obj(search_item_list=[_obj(aweme_info=vid_item)], has_more=hm, cursor=c30)
    if kind == "tt_top":
        return _obj(items=[vid_item], cursor=c30)
    return _obj(aweme_list=[vid_item], cursor=None if p2 else 20)


def _b_media_search(kind: str, p: Mapping[str, Any], t: str) -> dict[str, Any]:
    hid, p2 = content.hex_id(8, "ms", kind, t), _p2(p)
    if kind.startswith("tt_"):
        return _b_tt_ext(kind, p, t, hid, p2)
    if kind in {"yt_chan", "yt_tag"}:
        p2 = _p2(p, "continuationToken")
        vid = f"yt{hid[:8]}"
        v = _obj(type="video", id=vid, url=f"https://www.youtube.com/watch?v={vid}")
        v.update(title=f"Synth YT {t}", channel=_obj(id=f"UC{hid}", title="Synth Ch"))
        v.update(viewCountInt=9000, publishedTime="2026-12-15T00:00:00Z")
        tok = _cur(kind, t, p2, prefix="cont")
        if kind == "yt_tag":
            return _obj(videos=[v], continuationToken=tok)
        return _obj(
            videos=[v],
            channels=[],
            playlists=[],
            shorts=[],
            shelves=[],
            lives=[],
            continuationToken=tok,
        )
    if kind == "yt_typeahead":
        sug = _obj(
            text=t,
            type="channel",
            channel=_obj(id=f"UC{hid}", handle=f"@{hid[:6]}", name=t.title()),
        )
        return _obj(
            data=_obj(
                query=_str(p, "query"), suggestions=[sug, _obj(text=f"{t} tips", type="query")]
            )
        )
    if kind == "apple_music":
        row = _obj(
            id=hid,
            kind=_str(p, "type", "song"),
            title=f"{t.title()} Song",
            artist_name="Synth Artist",
        )
        row.update(url=f"https://music.apple.com/us/song/synth/{hid}", duration_ms=210000)
        return _obj(data=_obj(query=_str(p, "query"), type=_str(p, "type", "all"), results=[row]))
    if kind == "rumble":
        v = _obj(id=hid, url=f"https://rumble.com/v{hid}-synth.html", title=f"Rumble {t}")
        v.update(
            channel=_obj(name="Synth Rumble"), viewCountInt=1400, publishedAt="2026-12-14T12:00:00Z"
        )
        return _obj(
            query=_str(p, "query"),
            videos=[v],
            channels=[],
            playlists=[],
            shorts=[],
            lives=[],
            cursor=None if p2 else 2,
        )
    if kind == "flickr":
        pt = _obj(id=hid, url=f"https://www.flickr.com/photos/synth/{hid}/", title=f"Photo {t}")
        pt.update(description=f"Synthetic Flickr {t}.", author=_obj(name="Synth Photo"))
        return _obj(posts=[pt], cursor=None if p2 else "2", has_more=not p2)
    it = _obj(id=int(hid[:6], 16), url=f"https://www.cosmos.so/e/{hid[:6]}", caption=f"Cosmos {t}")
    it.update(owner=_obj(username="synth_cos"), created_at="2026-12-14T00:00:00Z")
    return _obj(items=[it], cursor=_cur("cosmos", t, p2), has_more=not p2, result_count=1)


def _live_social(kind: str, p: Mapping[str, Any], t: str) -> dict[str, Any]:
    h6, h = content.hex_id(6, "lsoc", kind, t), _handle_from(p, "synth")
    if kind == "ig_reels":
        # Live audit wraps reels in items[].media + paging_info (OpenAPI example is flat).
        c = f"RL{h6}{2 if (p2 := _p2(p, 'max_id')) else 1}"
        m = _obj(pk=f"igr_{c}", code=c, url=f"https://www.instagram.com/reel/{c}/")
        m.update(caption=_obj(text=f"IG reel @{h}."), play_count=14200, like_count=640)
        pi = _obj(max_id=_cur("ig.reels", t, p2), more_available=not p2)
        return _obj(items=[_obj(media=m)], paging_info=pi)
    if kind == "ig_posts":
        c = f"PT{h6}{2 if (p2 := _p2(p, 'next_max_id')) else 1}"
        it = _obj(pk=f"igp_{c}", code=c, url=f"https://www.instagram.com/p/{c}/")
        it.update(caption=_obj(text=f"IG post @{h}."), like_count=320, comment_count=14)
        return _obj(items=[it], next_max_id=_cur("ig.posts", t, p2), more_available=not p2)
    if kind == "x_posts":
        return _obj(tweets=[_x_tweet_obj(h, f"Full synthetic timeline note for @{h}.", seed=t)])
    if kind == "tt_videos":
        pg = 2 if (p2 := _p2(p, "max_cursor")) else 1
        it = _tt_vid_item(h, f"TikTok video @{h} p{pg}", seed=f"ttv:{t}:{pg}")
        return _obj(aweme_list=[it], has_more=0 if p2 else 1, max_cursor=_cur("tt.v", t, p2))
    pg = 2 if (p2 := _p2(p)) else 1
    rep = _obj(cid=f"tr_{h6}_{pg}", text="Agreed.", digg_count=3)
    rep["user"] = _obj(unique_id="synth_rep", nickname="Synth Reply")
    cm = _obj(cid=f"tc_{h6}_{pg}", text=f"Clip #{pg}.", digg_count=15)
    cm.update(reply_comment_total=2, user=_obj(unique_id="synth_tt", nickname="Synth TT"))
    cm["reply_comment"] = [rep]
    return _obj(comments=[cm], has_more=0 if p2 else 1, cursor=None if p2 else 20)


def _live_yt(kind: str, p: Mapping[str, Any], t: str) -> dict[str, Any]:
    hid, p2 = content.hex_id(8, "lyt", kind, t), _p2(p, "continuationToken")
    pg, tok, h6 = (2 if p2 else 1), _cur(f"yt.{kind}", t, p2, prefix="cont"), hid[:6]
    yt = "https://www.youtube.com"
    if kind == "shorts":
        s = _obj(id=f"ys{h6}{pg}", title=f"Short {pg}", url=f"{yt}/shorts/ys{h6}{pg}")
        return _obj(shorts=[s], continuationToken=tok)
    if kind == "playlists":
        pl = _obj(id=f"PL{hid}{pg}", title=f"Playlist {pg}", videoCount=12)
        pl["playlistUrl"] = f"{yt}/playlist?list=PL{hid}{pg}"
        return _obj(playlists=[pl], continuationToken=tok)
    if kind == "lives":
        lv = _obj(id=f"yl{h6}{pg}", title=f"Live {pg}", url=f"{yt}/watch?v=yl{h6}{pg}")
        return _obj(lives=[lv], continuationToken=tok)
    if kind == "comments":
        cm = _obj(id=f"yc_{h6}_{pg}", content=f"Helpful {pg}.", publishedTime=_ISO_TS)
        cm.update(author=_obj(name="@SynthViewer", isCreator=False))
        cm.update(engagement=_obj(likes=18, replies=3), repliesContinuationToken=f"yr:{h6}:p2")
        return _obj(comment_count=42, comments=[cm], continuationToken=tok)
    ch = _obj(id=f"UC{hid}", url=f"{yt}/@synth", handle="synth", title="Synth")
    vid = _obj(id=f"yv{h6}", url=_str(p, "url"), title=f"Video {h6}", channel=ch)
    vid["isPaidPromotion"] = True
    ev = [_obj(source="description", text="Use synthvpn.example/promo")]
    sp = _obj(name="SynthVPN", website="synthvpn.example/promo", confidence="high", evidence=ev)
    det = _obj(status="found", methods=["paid promotion badge"], transcriptAvailable=True)
    det["note"] = "Inferred from public metadata."
    return _obj(video=vid, suspectedSponsors=[sp], sponsorDetection=det)


def _live_fb_rd_li(kind: str, p: Mapping[str, Any], t: str) -> dict[str, Any]:
    hid, u, p2 = content.hex_id(8, "lfl", kind, t), _str(p, "url"), _p2(p)
    pg, h6 = (2 if p2 else 1), hid[:6]
    if kind in {"fb_posts", "fb_group_posts"}:
        seg = "groups/acme" if kind == "fb_group_posts" else "acme"
        pid = _synth_luhn_id("fbp", kind, t, pg, length=16)
        pt = _obj(id=f"fb_{h6}_{pg}", text=f"FB update #{pg}.", publishTime=1797300000)
        pt.update(permalink=f"https://www.facebook.com/{seg}/posts/{pid}", reactionCount=77)
        pt.update(commentCount=8, share_count=3, media=_obj(url=_cdn("fb", f"p-{h6}-{pg}")))
        return _obj(posts=[pt], cursor=_cur(f"fb.{kind}", t, p2))
    if kind == "fb_comments":
        fid = _synth_luhn_id("fbc", t, length=16)
        cm = _obj(id=f"fc_{h6}_{pg}", text=f"FB comment #{pg}.", reaction_count=7)
        cm.update(created_at=_ISO_TS, author=_obj(name="Synth Reader"), reply_count=2)
        cm.update(feedback_id=fid, expansion_token=f"fbexp:{h6}:{pg}")
        return _obj(feedback_id=fid, comments=[cm], cursor=_cur("fb.cm", t, p2))
    if kind == "rd_profile":
        d = _obj(id=f"t2_{h6}", username=_slug(u, "synth_rd"), url=u, total_karma=2468)
        d.update(created_utc=1797300000, link_karma=None, comment_karma=None)
        return d
    if kind == "li_post":
        cm = _obj(author="Jane Synth", text="Great!", datePublished="2026-12-15", reactionCount=7)
        d = _obj(activityUrn=f"urn:li:activity:{hid}", url=u, author=_obj(name="Synth Author"))
        d.update(description=f"LinkedIn launch {h6}\nSecond line.", datePublished="2026-12-15")
        d.update(likeCount=42, commentCount=2, comments=[cm])
        return d
    pg = 2 if (p2 := _p2(p, "page")) else 1
    slug = _slug(u.rstrip("/").removesuffix("/posts"), "acme")
    pt = _obj(id=f"cp_{h6}_{pg}", url=f"https://www.linkedin.com/posts/{slug}_p{pg}")
    pt.update(datePublished="2026-12-15", text=f"Line one {slug} p{pg}\nLine two details.")
    return _obj(posts=[pt], page=pg, next_page=None if p2 else 2)


def _live_micro(kind: str, p: Mapping[str, Any], t: str) -> dict[str, Any]:
    hid, h, u = content.hex_id(8, "lmc", kind, t), _handle_from(p, "synth"), _str(p, "url")
    h6 = hid[:6]
    if kind == "th_post":
        pt = _obj(pk=hid, code=f"TH{h6}", url=u, taken_at=1797300000, like_count=64)
        pt.update(caption=_obj(text=f"Threads post {h6}."), user=_obj(username="synth_th"))
        pt["text_post_app_info"] = _obj(direct_reply_count=6, repost_count=4)
        cm = _obj(pk=f"tc_{h6}", caption=_obj(text="Threads reply."), user=_obj(username="th_rep"))
        return _obj(post=pt, comments=[cm])
    if kind == "th_posts":
        pt = _obj(id=f"tp_{h6}", pk=f"tp_{h6}", code=f"TP{h6}", like_count=48, taken_at=1797300000)
        pt.update(url=f"https://www.threads.net/@{h}/post/TP{h6}", user=_obj(username=h))
        return _obj(posts=[_obj(**pt, caption=_obj(text=f"Threads feed @{h}."))])
    if kind == "bs_posts":
        pg = 2 if (p2 := _p2(p)) else 1
        pt = _obj(uri=f"at://did:plc:{hid}/app.bsky.feed.post/3k{h6}{pg}", cid=f"bafy{h6}{pg}")
        pt.update(likeCount=22, replyCount=4, repostCount=5, author=_obj(handle=h))
        pt["record"] = _obj(text=f"Bluesky feed #{pg}.", createdAt=_ISO_TS)
        return _obj(feed=[pt], cursor=_cur("bsky.posts", t, p2))
    if kind == "bs_post":
        pt = _obj(uri=f"at://did:plc:{hid}/app.bsky.feed.post/3p{h6}", url=u, likeCount=19)
        pt.update(author=_obj(displayName="Sky Dev", handle="sky.bsky.social"), replyCount=3)
        pt.update(repostCount=5, record=_obj(text=f"Bluesky post {h6}.", createdAt=_ISO_TS))
        rp = _obj(record=_obj(text="Inline reply."), author=_obj(handle="rep.bsky.social"))
        return _obj(post=pt, replies=[_obj(post=rp)])
    pg = 2 if (p2 := _p2(p, "next_max_id")) else 1
    acct, base_u = (
        _obj(acct=h, display_name=f"{h.title()} Truth"),
        f"https://truthsocial.com/@{h}/posts",
    )
    tid = _synth_luhn_id("tsp", t, pg, length=18)
    p1 = _obj(id=tid, url=f"{base_u}/{tid}", account=acct, created_at=_ISO_TS)
    p1.update(favourites_count=30, replies_count=4, reblogs_count=7)
    p1.update(content="<p>First paragraph.</p><p>Second paragraph.</p>", media_attachments=[])
    p2i = _obj(id=f"ts_{h6}_{pg}", url=f"{base_u}/{h6}_{pg}", account=acct)
    p2i.update(content="", media_attachments=[_obj(type="image", description="Chart graphic")])
    p3i = _obj(id=f"tsv_{h6}_{pg}", url=f"{base_u}/v_{h6}_{pg}", account=acct, text="")
    p3i.update(content="<p></p>", signature="WyJhbm9uOnN5bnRoIiwxLDBd")
    p3i["media_attachments"] = [_obj(type="video", description=None)]
    return _obj(posts=[p1, p2i, p3i], next_max_id=_cur("ts.posts", t, p2))


def _live_stream(kind: str, p: Mapping[str, Any], t: str) -> dict[str, Any]:
    h6, h, u = content.hex_id(6, "lst", kind, t), _handle_from(p, "synth"), _str(p, "url")
    if kind == "tw_schedule":
        s1 = _obj(id=f"s1_{h6}", startAt="2026-12-20T18:00:00Z", endAt="2026-12-20T20:00:00Z")
        s1.update(title="Code Jam", category=_obj(name="Software"), isCancelled=False)
        s2 = _obj(id=f"s2_{h6}", startAt="2026-12-21T18:00:00Z", title="QA", isCancelled=True)
        s2["category"] = _obj(name="Just Chatting")
        return _obj(channel=_obj(displayName=h.title(), login=h, schedule=_obj(segments=[s1, s2])))
    if kind == "tw_clip":
        cl = _obj(id=f"cl_{h6}", title=f"Boss Clear {h6}", viewCount=9876, url=u)
        cl["broadcaster"] = _obj(displayName="SynthPro", login="synthpro")
        return _obj(data=_obj(clip=cl))
    if kind == "tw_videos":
        # Live audit returns videos[] + cursor/pageInfo (OpenAPI example pastes profile allVideos).
        pg = 2 if (p2 := _p2(p)) else 1
        cur = _cur("tw.v", t, p2)
        v = _obj(id=f"tv_{h6}_{pg}", title=f"VOD {h} #{pg}", viewCount=3200, publishedAt=_ISO_TS)
        v["url"] = f"https://www.twitch.tv/videos/{int(h6, 16) + pg}"
        return _obj(videos=[v], cursor=cur, pageInfo=_obj(hasNextPage=not p2, endCursor=cur))
    if kind == "rm_video":
        d = _obj(id=f"rv_{h6}", title=f"Rumble {h6}", url=u, publishedAt=_ISO_TS)
        d.update(viewCountInt=1400, channel=_obj(name="Synth Rumble"))
        return d
    if kind == "kk_video":
        v = _obj(id=f"kv_{h6}", title=f"Boss Run {h6}", channel_slug="synthkick", view_count=900)
        v.update(description=f"Archived gameplay replay {h6}.", created_at=_ISO_TS, url=u)
        return _obj(video=v)
    if kind == "kk_clip":
        c = _obj(id=f"kc_{h6}", title=f"Kick Clutch {h6}", likes_count=55, views=800)
        c.update(channel=_obj(slug="synthkick"), url=u)
        return _obj(clip=c)
    on, slug = ("offline" not in t.lower()), _slug(u, "synthkick")
    st = _obj(session_title=f"Rank {slug}", viewer_count=1200, categories=[_obj(name="Chess")])
    return _obj(channel=slug, is_live=on, livestream=st if on else None)


def _live_sn_gh(kind: str, p: Mapping[str, Any], t: str) -> dict[str, Any]:
    hid, h, u = content.hex_id(8, "lsg", kind, t), _handle_from(p, "synthdev"), _str(p, "url")
    h6, pg = hid[:6], 2 if (p2 := _p2(p)) else 1
    if kind == "sn_comments":
        rc = [_obj(reactTypeId=1, reactCount=829), _obj(reactTypeId=2, reactCount=11)]
        cm = _obj(replyText=f"Spotlight #{pg}!", replyPosterDisplayName="SynthSnapper")
        cm.update(replyTimestampMs="1797300000000", threadedReplyCount=4, reactCounts=rc)
        return _obj(snapId=f"snap_{h6}", comments=[cm], cursor=_cur("sn.cm", t, p2), hasMore=not p2)
    if kind == "sn_spotlight":
        sp = _obj(
            snapId=f"snap_{h6}", llmTitle=f"Trick Shot {h6}", viewCount=5400, durationMs=11200
        )
        sp.update(description=f"Synthetic spotlight {h6}.", uploadDateMs=1797300000000)
        sp["creator"] = _obj(personCreator=_obj(name="SnapStar", username="snapstar"))
        return _obj(spotlight=sp)
    if kind == "gh_activity":
        repo = _obj(text=f"{h}/synth-repo", url=f"https://github.com/{h}/synth-repo")
        det = [_obj(text=f"{h}/synth-repo 3 commits (p{pg})", repository=repo, links=[repo])]
        act = _obj(summary=f"Created 3 commits (p{pg})", details=det)
        return _obj(username=h, year=2026, activity=[act], cursor=None if p2 else 2)
    if kind == "gh_contrib":
        d1 = _obj(date="2026-12-14", contribution_count=5)
        d2 = _obj(date="2026-12-15", contribution_count=0)
        return _obj(username=h, contributions=_obj(total_contributions=412, days=[d1, d2]))
    if kind == "gh_repo":
        slug = _slug(u, "synth-repo")
        r = _obj(
            id=int(hid[:8], 16), name=slug, url=u, description=f"Synth {slug}.", language="Python"
        )
        r.update(stars_count=320, forks_count=45)
        return _obj(repository=r)
    r = _obj(id=int(h6, 16) + pg, name=f"synth-repo-{pg}", stars_count=120, forks_count=15)
    r.update(url=f"https://github.com/{h}/synth-repo-{pg}", language="Python")
    return _obj(repositories=[r], cursor=None if p2 else 2)


def _live_media_a(kind: str, p: Mapping[str, Any], t: str) -> dict[str, Any]:
    h6, aid = content.hex_id(6, "lma", kind, t), _str(p, "id") or _slug(_str(p, "url"), "1")
    if kind == "pin_topic":
        pid = _synth_luhn_id("pint", t, length=18)
        ru = f"https://www.pinterest.com/ideas/minimal-desk/{pid}/"
        d = _obj(id=pid, name="Desk Setup", url=_str(p, "url"), search_count=12000)
        ref = _obj(label="Desk", name="Minimal Desk", url=ru)
        return _obj(**d, updated_at=_ISO_TS, refinements=[ref])
    if kind == "sp_artist":
        trk = _obj(track=_obj(id=f"spt_{h6}", name="Midnight Synth", playcount="1200000"))
        alb_id = f"spa_{h6}"
        alb = _obj(id=alb_id, name="Neon Horizons", type="ALBUM", uri=f"spotify:album:{alb_id}")
        alb.update(label="Synth Records", date=_obj(day=1, month=1, year=2024, precision="DAY"))
        alb.update(tracks=_obj(totalCount=12))
        alb["sharingInfo"] = _obj(
            shareId=f"sh_{h6}", shareUrl=f"https://open.spotify.com/album/{alb_id}"
        )
        prof = _obj(name=f"Synth Wave {h6}", biography=_obj(text="Synthetic electronic duo."))
        st = _obj(followers=5000, monthlyListeners=88000)
        return _obj(id=aid, profile=prof, stats=st, discography=_obj(topTracks=[trk], albums=[alb]))
    if kind == "am_artist":
        d = _obj(id=aid, name=f"Synth Composer {h6}", editorial_notes=_obj(standard="Ambient."))
        d.update(top_songs=[_obj(title="Dawn", duration_ms=239700)])
        d["albums"] = [_obj(title="Horizons", url=f"https://music.apple.com/us/album/h/{h6}")]
        return _obj(data=d)
    if kind == "am_album":
        tk = _obj(id=f"am_{h6}", kind="song", title="Track 1", duration_ms=180000, track_number=1)
        d = _obj(id=aid, kind="album", title="Horizons", artist_name="Synth Composer")
        return _obj(data=_obj(**d, release_info="Dec 1, 2026\n1 song, 3 minutes", tracks=[tk]))
    d = _obj(id=aid, kind="song", title="Dawn", artist_name="Synth Composer", album="Horizons")
    return _obj(data=_obj(**d, duration_ms=239700, track_number=1, explicit=False))


def _live_media_b(kind: str, p: Mapping[str, Any], t: str) -> dict[str, Any]:
    h6, u, p2 = content.hex_id(6, "lmb", kind, t), _str(p, "url"), _p2(p)
    pg = 2 if p2 else 1
    h = (_str(p, "handle") or urlsplit(u).path.strip("/").split("/")[0] or "synth").lstrip("@")
    if kind == "kw_profile":
        d = _obj(id=int(h6, 16), eid=f"3x{h6}", handle=h, username=f"{h.title()} Kwai")
        d.update(bio=f"Kwai @{h}.", url=f"https://www.kwai.com/@{h}", verified=True)
        d.update(follower_count=3400, following_count=12, like_count=85000, public_post_count=42)
        return _obj(data=d)
    if kind in {"kw_posts", "kw_post"}:
        pt = _obj(id=f"kw_{h6}_{pg}", photo_id=int(h6, 16) + pg, url=u, caption=f"Kwai #{pg} {h6}")
        pt.update(created_at=_ISO_TS, view_count=1200, like_count=90, comment_count=5)
        pt["author"] = _obj(handle=h, username=f"{h.title()} Kwai")
        if kind == "kw_post":
            return _obj(data=pt)
        pt["url"] = f"https://www.kwai.com/@{h}/photo/{h6}{pg}"
        return _obj(data=_obj(posts=[pt], albums=[], cursor=_cur("kw.p", t, p2), has_more=not p2))
    if kind == "linkme":
        sl = _slug(u, "synthcreator")
        b = f"https://{sl}.example.com"
        wl = [
            _obj(title="Social", links=[_obj(faceValue="Work", linkValue=f"{b}/w")]),
            _obj(title="Blog", links=[_obj(faceValue="Blog", linkValue=f"{b}/b")]),
        ]
        il = [
            _obj(title="Email", links=[_obj(linkValue="private-synth@example.invalid")]),
            _obj(title="Phone", links=[_obj(linkValue="+1-555-0199")]),
        ]
        return _obj(profile=_obj(username=sl, bio=f"Linkme @{sl}.", webLinks=wl, infoLinks=il))
    if kind == "sc_track":
        d = _obj(id=int(h6, 16), title=f"Beat {_slug(u, 'beat')}", permalink_url=u, likes_count=88)
        d.update(playback_count=4321, user=_obj(username="synthdj"))
        return d
    if kind == "sc_artist":
        d = _obj(id=f"sa_{h6}", username=h, full_name=f"{h.title()} DJ", likes_count=210)
        d.update(track_count=14, followers_count=6400)
        return d
    trk = _obj(
        id=int(h6, 16) + pg, title=f"Loop #{pg}", permalink_url=f"https://soundcloud.com/{h}/l{pg}"
    )
    trk.update(likes_count=33, playback_count=1500)
    return _obj(tracks=[trk], cursor=_cur("sc.t", t, p2))


_GROUPS: Final[dict[str, _GroupFn]] = {
    "google": _b_google,
    "linkedin": _b_linkedin,
    "reddit": _b_reddit,
    "instagram": _b_instagram,
    "ty": _b_threads_yt,
    "fb": _b_facebook,
    "fb_item": _b_fb_item,
    "creators": _b_creators,
    "misc": _b_misc,
    "social_search": _b_social_search,
    "media_search": _b_media_search,
    "live_social": _live_social,
    "live_yt": _live_yt,
    "live_fb_rd_li": _live_fb_rd_li,
    "live_micro": _live_micro,
    "live_stream": _live_stream,
    "live_sn_gh": _live_sn_gh,
    "live_media_a": _live_media_a,
    "live_media_b": _live_media_b,
}

# "METHOD /vN/path|req_csv|any_csv|cacheable(0/1)|primary_field|group:sub"
_RAW_ROUTES: Final[tuple[str, ...]] = (
    "GET /v1/google/search|query||0|results|google:search",
    "GET /v1/google/company/ads||domain,advertiser_id|0|ads|google:ads",
    "GET /v1/google/adLibrary/advertisers/search|query||0|advertisers|social_search:g_adv",
    "GET /v1/google/ad|url||1|creativeId|google:ad",
    "GET /v1/linkedin/company|url||0|name|linkedin:company",
    "GET /v1/linkedin/profile|url||0|name|linkedin:profile",
    "GET /v1/linkedin/search/jobs|query||0|jobs|linkedin:jobs",
    "GET /v1/linkedin/search/posts|query||0|posts|linkedin:posts",
    "GET /v1/linkedin/ads/search||keyword,company,companyId|0|ads|social_search:li_ads",
    "GET /v1/reddit/subreddit|subreddit||1|posts|reddit:subreddit",
    "GET /v1/reddit/search|query||0|posts|reddit:search",
    "GET /v1/reddit/subreddit/search|subreddit||0|posts|social_search:rd_sub",
    "GET /v1/reddit/post|url||0|title|reddit:post",
    "GET /v1/reddit/post/comments|url||0|comments|reddit:comments",
    "POST /v1/reddit/post/comments|url||0|comments|reddit:comments",
    "GET /v1/instagram/profile|handle||1|data|instagram:profile",
    "GET /v1/instagram/search|query||0|users|social_search:ig_search",
    "GET /v1/instagram/search/popular|query||0|posts|social_search:ig_pop",
    "GET /v1/instagram/search/hashtag|hashtag||0|posts|social_search:ig_tag",
    "GET /v1/instagram/search/profiles|query||0|profiles|instagram:search",
    "GET /v2/instagram/reels/search|query||0|reels|social_search:ig_reels",
    "GET /v1/instagram/post|url||1|data|instagram:post",
    "GET /v2/instagram/post/comments|url||0|comments|instagram:comments",
    "GET /v2/instagram/media/transcript|url||1|transcripts|instagram:transcript",
    "GET /v1/threads/profile|handle||1|username|ty:th_profile",
    "GET /v1/threads/search|query||0|posts|ty:th_search",
    "GET /v1/threads/search/users|query||0|users|social_search:th_users",
    "GET /v1/youtube/channel||channelId,handle,url|1|channelId|ty:yt_channel",
    "GET /v1/youtube/video|url||1|title|ty:yt_video",
    "GET /v1/youtube/video/transcript|url||1|transcript|ty:yt_transcript",
    "GET /v1/youtube/search|query||0|videos|ty:yt_search",
    "GET /v1/youtube/channel/search|handle,query||0|videos|media_search:yt_chan",
    "GET /v1/youtube/search/hashtag|hashtag||0|videos|media_search:yt_tag",
    "GET /v1/youtube/search/typeahead|query||0|data|media_search:yt_typeahead",
    "GET /v1/facebook/profile|url||1|name|fb:profile",
    "GET /v1/facebook/post|url||1|post_id|fb_item:post",
    "GET /v1/facebook/search/videos|query||0|videos|social_search:fb_videos",
    "GET /v1/facebook/events|url||0|events|fb:events",
    "GET /v1/facebook/events/search|query||0|events|fb:events",
    "GET /v1/facebook/marketplace/item||url,id|0|title|fb_item:mkt_item",
    "GET /v1/facebook/marketplace/location/search|query||0|locations|fb:mkt_loc",
    "GET /v1/facebook/marketplace/search|lat,lng||0|listings|fb:mkt_search",
    "GET /v1/facebook/adLibrary/ad||url,id|1|adArchiveID|fb_item:ad_item",
    "GET /v1/facebook/adLibrary/search/ads|query||0|searchResults|fb:search_ads",
    "POST /v1/facebook/adLibrary/search/ads|query||0|searchResults|fb:search_ads",
    "GET /v1/facebook/adLibrary/company/ads||pageId,companyName|0|results|fb:company_ads",
    "POST /v1/facebook/adLibrary/company/ads||pageId,companyName|0|results|fb:company_ads",
    "GET /v1/facebook/adLibrary/search/companies|query||0|searchResults|social_search:fb_companies",
    "GET /v1/pinterest/search|query||0|pins|creators:pin_search",
    "GET /v1/pinterest/pin|url||1|entityId|creators:pin_item",
    "GET /v1/twitch/profile|handle||1|displayName|creators:twitch",
    "GET /v1/spotify/search|query||0|tracksV2|creators:spotify",
    "GET /v1/spotify/track||url,id|0|name|creators:spotify_track",
    "GET /v1/apple-music/search|query||0|data|media_search:apple_music",
    "GET /v1/rumble/search|query||0|videos|media_search:rumble",
    "GET /v1/flickr/search|query||0|posts|media_search:flickr",
    "GET /v1/cosmos/search|query||0|items|media_search:cosmos",
    "GET /v1/snapchat/profile|handle||0|userProfile|creators:snapchat",
    "GET /v1/telegram/channel|handle||1|name|creators:telegram",
    "GET /v1/amazon/shop|url||0|name|misc:amazon",
    "GET /v1/linktree|url||1|links|misc:linktree",
    "GET /v1/truthsocial/post|url||0|content|misc:truthsocial",
    "GET /v1/twitter/profile|handle||1|legacy|misc:x_profile",
    "GET /v1/twitter/tweet|url||1|legacy|misc:x_tweet",
    "GET /v1/twitter/search/posts|query||0|posts|social_search:x_search",
    "GET /v1/tiktok/profile||handle,user_id|1|user|misc:tt_profile",
    "GET /v2/tiktok/video|url||1|aweme_detail|misc:tt_video",
    "GET /v1/tiktok/user/audience|handle||0|audienceLocations|misc:tt_audience",
    "GET /v1/tiktok/search/keyword|query||0|search_item_list|media_search:tt_kw",
    "GET /v1/tiktok/search/top|query||0|items|media_search:tt_top",
    "GET /v1/tiktok/search/hashtag|hashtag||0|aweme_list|media_search:tt_tag",
    "GET /v1/tiktok/search/users|query||0|users|media_search:tt_users",
    "GET /v1/tiktok/search/suggestions|query||0|suggestions|media_search:tt_suggest",
    "GET /v1/tiktok/shop/search|query||0|products|misc:tt_shop",
    "GET /v1/tiktok/ad-library/search|||0|ads|misc:tt_ads",
    "GET /v1/instagram/user/reels||handle,user_id|0|items|live_social:ig_reels",
    "GET /v2/instagram/user/posts|handle||0|items|live_social:ig_posts",
    "GET /v1/twitter/user-tweets|handle||0|tweets|live_social:x_posts",
    "GET /v3/tiktok/profile/videos||handle,user_id|0|aweme_list|live_social:tt_videos",
    "GET /v1/tiktok/video/comments|url||0|comments|live_social:tt_comments",
    "GET /v1/youtube/channel/shorts||handle,channelId|0|shorts|live_yt:shorts",
    "GET /v1/youtube/channel/playlists||handle,channelId|0|playlists|live_yt:playlists",
    "GET /v1/youtube/channel/lives||handle,channelId|0|lives|live_yt:lives",
    "GET /v1/youtube/video/comments|url||0|comments|live_yt:comments",
    "GET /v1/youtube/video/sponsors|url||0|video|live_yt:sponsors",
    "GET /v1/facebook/profile/posts||url,pageId|0|posts|live_fb_rd_li:fb_posts",
    "GET /v1/facebook/group/posts||url,group_id|0|posts|live_fb_rd_li:fb_group_posts",
    "GET /v1/facebook/post/comments||url,feedback_id|0|comments|live_fb_rd_li:fb_comments",
    "GET /v1/reddit/profile|url||0|username|live_fb_rd_li:rd_profile",
    "GET /v1/threads/post|url||1|post|live_micro:th_post",
    "GET /v1/threads/user/posts|handle||0|posts|live_micro:th_posts",
    "GET /v1/bluesky/user/posts||handle,user_id|0|feed|live_micro:bs_posts",
    "GET /v1/bluesky/post|url||0|post|live_micro:bs_post",
    "GET /v1/truthsocial/user/posts||handle,user_id|0|posts|live_micro:ts_posts",
    "GET /v1/linkedin/post|url||0|activityUrn|live_fb_rd_li:li_post",
    "GET /v1/linkedin/company/posts|url||0|posts|live_fb_rd_li:li_company_posts",
    "GET /v1/twitch/user/schedule|handle||0|channel|live_stream:tw_schedule",
    "GET /v1/twitch/clip|url||1|data|live_stream:tw_clip",
    "GET /v1/twitch/user/videos|handle||0|videos|live_stream:tw_videos",
    "GET /v1/rumble/video|url||0|title|live_stream:rm_video",
    "GET /v1/kick/video|url||0|video|live_stream:kk_video",
    "GET /v1/kick/clip|url||0|clip|live_stream:kk_clip",
    "GET /v1/kick/livestream|url||0|channel|live_stream:kk_live",
    "GET /v1/snapchat/spotlight/comments|url||0|comments|live_sn_gh:sn_comments",
    "GET /v1/snapchat/spotlight|url||0|spotlight|live_sn_gh:sn_spotlight",
    "GET /v1/github/user/activity||url,handle|0|activity|live_sn_gh:gh_activity",
    "GET /v1/github/user/contributions||url,handle|0|contributions|live_sn_gh:gh_contrib",
    "GET /v1/github/repository|url||0|repository|live_sn_gh:gh_repo",
    "GET /v1/github/user/repositories||url,handle|0|repositories|live_sn_gh:gh_repos",
    "GET /v1/pinterest/topic|url||0|refinements|live_media_a:pin_topic",
    "GET /v1/spotify/artist||url,id|0|profile|live_media_a:sp_artist",
    "GET /v1/apple-music/artist||url,id|0|data|live_media_a:am_artist",
    "GET /v1/apple-music/album||url,id|0|data|live_media_a:am_album",
    "GET /v1/apple-music/track||url,id|0|data|live_media_a:am_track",
    "GET /v1/kwai/profile||url,handle|0|data|live_media_b:kw_profile",
    "GET /v1/kwai/user/posts||url,handle|0|data|live_media_b:kw_posts",
    "GET /v1/kwai/post|url||0|data|live_media_b:kw_post",
    "GET /v1/linkme|url||1|profile|live_media_b:linkme",
    "GET /v1/soundcloud/track|url||0|title|live_media_b:sc_track",
    "GET /v1/soundcloud/artist||url,handle|0|username|live_media_b:sc_artist",
    "GET /v1/soundcloud/artist/tracks||url,handle|0|tracks|live_media_b:sc_tracks",
)


def _parse_routes() -> tuple[_RouteSpec, ...]:
    parsed: list[_RouteSpec] = []
    for row in _RAW_ROUTES:
        head, req_csv, any_csv, cache_flag, primary, builder = row.split("|")
        raw_method, path = head.split(" ", 1)
        method: Literal["GET", "POST"] = "POST" if raw_method == "POST" else "GET"
        slug = re.sub(r"^/v\d+/", "", path).lower().replace("-", "_").replace("/", ".")
        op = f"{slug}.post" if method == "POST" else slug
        parsed.append((op, method, path, req_csv, any_csv, cache_flag == "1", primary, builder))
    return tuple(parsed)


_ROUTES: Final[tuple[_RouteSpec, ...]] = _parse_routes()
_PRIMARY_BY_OP: Final[dict[str, str]] = {
    "account.credit_balance": "creditCount",
    **{r[0]: r[6] for r in _ROUTES},
}


def _retry_headers(kind: ErrorKind, ctx: ErrorContext) -> dict[str, str]:
    if not ctx.retry_after_header:
        return {}
    if kind is ErrorKind.RATE_LIMITED:
        return {"Retry-After": str(60 if ctx.retry_after is None else ctx.retry_after)}
    if kind is ErrorKind.SERVICE_UNAVAILABLE:
        return {"Retry-After": str(5 if ctx.retry_after is None else ctx.retry_after)}
    if kind is ErrorKind.SERVER_ERROR and ctx.retry_after is not None:
        return {"Retry-After": str(ctx.retry_after)}
    return {}


class ScrapeCreatorsPlugin(ProviderPlugin):
    """ScrapeCreators social/search/commerce API mock plugin."""

    name: ClassVar[str] = _PROVIDER
    hosts: ClassVar[frozenset[str]] = _HOSTS
    key_format: ClassVar[KeyFormat] = KeyFormat(prefix="sc_", body_length=32)

    def operations(self) -> Sequence[Operation]:
        def make(spec: _RouteSpec) -> Operation:
            async def handler(ctx: OperationContext) -> MockResponse:
                return await self._dispatch(spec, ctx)

            return Operation(spec[0], spec[1], spec[2], handler)

        acct = (
            Operation(
                "account.credit_balance", "GET", "/v1/account/credit-balance", self._balance, False
            ),
            Operation(
                "account.api_usage", "GET", "/v1/account/get-api-usage", self._api_usage, False
            ),
            Operation(
                "account.daily_usage",
                "GET",
                "/v1/account/get-daily-usage-count",
                self._daily,
                False,
            ),
            Operation(
                "account.most_used_routes",
                "GET",
                "/v1/account/get-most-used-routes",
                self._top,
                False,
            ),
        )
        return (*acct, *(make(spec) for spec in _ROUTES))

    def credentials(self, request: Request, store: MockStore) -> Credentials:
        return Credentials(key=header_value(request, "x-api-key"))

    def default_seed(self) -> ProviderSeed:
        alpha = AccountSeed(
            id="sc-team-alpha", plan="Freelance", credit_limit=Decimal(25000), reset_rule="none"
        )
        beta = AccountSeed(
            id="sc-team-beta", plan="Starter", credit_limit=Decimal(100), reset_rule="none"
        )
        k1 = KeySeed(
            label="team-a-primary",
            account_id="sc-team-alpha",
            env_var="POLYWEB_SCRAPECREATORS_API_KEY",
        )
        k2 = KeySeed(label="team-a-secondary", account_id="sc-team-alpha")
        k3 = KeySeed(label="team-a-capped", account_id="sc-team-alpha", credit_limit=Decimal(5))
        k4 = KeySeed(label="team-b-primary", account_id="sc-team-beta")
        return ProviderSeed(accounts=(alpha, beta), keys=(k1, k2, k3, k4))

    def default_pricing(self) -> Sequence[PriceRule]:
        specs = (
            ("request", 1, "request"),
            ("media_download", 10, "request"),
            ("instagram.comments.replies", 15, "request"),
            ("google.company_ads.details", 25, "request"),
            ("tiktok.audience", 26, "request"),
            ("ai_transcript.minute", 10, "minute"),
        )
        return tuple(
            PriceRule(
                provider=self.name,
                operation=op,
                credits_per_unit=Decimal(c),
                usd_per_unit=Decimal(c) * _USD_PER_CREDIT,
                unit=u,
            )
            for op, c, u in specs
        )

    def error(self, kind: ErrorKind, context: ErrorContext) -> MockResponse:
        def_status, code, def_msg = _ERRORS[kind]
        status = context.status or def_status
        if kind is ErrorKind.QUOTA_EXHAUSTED and context.scope == "key":
            code, def_msg = "api_key_credit_limit_exceeded", "API key credit limit exceeded."
        msg = context.message or (def_msg if status == def_status else _phrase(status, def_msg))
        body = _obj(success=False, credits_charged=0, error=code, errorStatus=status, message=msg)
        if context.account is not None and context.store is not None:
            body["credits_remaining"] = _rem(context.store, context.account.id)
        return MockResponse(status=status, body=body, headers=_retry_headers(kind, context))

    def not_found(self, request: Request, status: int) -> MockResponse:
        code = "method_not_allowed" if status == 405 else "not_found"
        msg = _phrase(status, "Not Found")
        body = _obj(success=False, credits_charged=0, error=code, errorStatus=status, message=msg)
        return MockResponse(status=status, body=body)

    def drop_required_field(self, operation: str, body: Any) -> Any:
        victim = _PRIMARY_BY_OP.get(operation)
        if isinstance(body, dict) and victim in body:
            return {k: v for k, v in body.items() if k != victim}
        return super().drop_required_field(operation, body)

    def admin_routes(self, router: APIRouter, store: MockStore, access: AdminAccess) -> None:
        @router.get("/scrapecreators/counters")
        async def counters() -> dict[str, Any]:
            entries = store.log_tail(self.name, limit=10_000)
            by_op: dict[str, int] = {}
            by_key: dict[str, int] = {}
            by_status: dict[str, int] = {}
            for e in entries:
                by_op[e.operation] = by_op.get(e.operation, 0) + 1
                by_key[e.key_label] = by_key.get(e.key_label, 0) + 1
                sk = "dropped" if e.status is None else str(e.status)
                by_status[sk] = by_status.get(sk, 0) + 1
            return _obj(total=len(entries), by_operation=by_op, by_key=by_key, by_status=by_status)

    async def _balance(self, ctx: OperationContext) -> MockResponse:
        assert ctx.principal.account is not None
        rem = _rem(ctx.store, ctx.principal.account.id)
        body = _obj(success=True, creditCount=rem, message=f"You have {rem} credits remaining.")
        return MockResponse(status=200, body=body, media_type="text/plain; charset=utf-8")

    def _team_logs(self, ctx: OperationContext, *, with_bodies: bool = False) -> list[Any]:
        assert ctx.principal.account is not None
        acct_id = ctx.principal.account.id
        labels = {k.label for k in ctx.store.keys(self.name) if k.account_id == acct_id}
        entries = ctx.store.log_tail(self.name, limit=1000, with_bodies=with_bodies)
        return [e for e in entries if e.key_label in labels]

    async def _api_usage(self, ctx: OperationContext) -> MockResponse:
        ep = _str(ctx.request.query_params, "endpoint")
        sc = _str(ctx.request.query_params, "statusCode")
        items = []
        for e in self._team_logs(ctx):
            if (ep and ep not in e.path) or (sc and str(e.status) != sc):
                continue
            ok = bool(e.status and 200 <= e.status < 300)
            row = _obj(id=content.stable_uuid(self.name, "usage", e.id), endpoint=e.path)
            row.update(status_code=e.status, duration_ms=int(e.latency_ms), success=ok)
            row["response_time"] = _iso_ms(e.ts)
            items.append(row)
        return MockResponse(status=200, body=items)

    async def _daily(self, ctx: OperationContext) -> MockResponse:
        assert ctx.principal.account is not None
        acct_id = ctx.principal.account.id
        by_day: dict[str, list[int]] = {}
        for row in ctx.store.ledger(self.name, limit=1000):
            if row.account_id != acct_id:
                continue
            day = row.ts.astimezone(UTC).strftime("%Y-%m-%dT00:00:00.000Z")
            b = by_day.setdefault(day, [0, 0])
            b[0], b[1] = b[0] + int(row.credits), b[1] + 1
        out = [
            _obj(usage_date=d, total_credits=str(c), request_count=str(n))
            for d, (c, n) in sorted(by_day.items())
        ]
        return MockResponse(status=200, body=out)

    async def _top(self, ctx: OperationContext) -> MockResponse:
        stats: dict[str, list[int]] = {}
        for e in self._team_logs(ctx, with_bodies=True):
            if e.path.startswith("/v1/account/"):
                continue
            bucket = stats.setdefault(e.path, [0, 0])
            bucket[0] += 1
            bucket[1] += _logged_credits(e.response_body)
        ranked = sorted(stats.items(), key=lambda x: (-x[1][0], -x[1][1], x[0]))[:20]
        out = [
            _obj(base_endpoint=p, call_count=str(n), total_credits=str(c)) for p, (n, c) in ranked
        ]
        return MockResponse(status=200, body=out)

    def _missing_resource(
        self, op: str, params: Mapping[str, Any], target: str, store: MockStore, acct_id: str
    ) -> MockResponse | None:
        if op == "snapchat.profile" and _str(params, "handle").lower().startswith(
            _MISSING_PREFIXES
        ):
            ok, msg = True, "Profile not found"
        elif op == "reddit.post" and any(t in target.lower() for t in _MISSING_PREFIXES):
            ok, msg = False, "Post not found"
        else:
            return None
        body = _obj(success=ok, credits_remaining=_rem(store, acct_id), credits_charged=0)
        body.update(error="not_found", errorStatus=404, message=msg)
        return MockResponse(status=404, body=body)

    async def _dispatch(self, spec: _RouteSpec, ctx: OperationContext) -> MockResponse:
        params = _read_params(ctx, spec[1])
        if isinstance(params, MockResponse):
            return params
        if (err := _validate_route(ctx, spec, params)) is not None:
            return err
        target = _target_key(spec, params)
        ctx.match_key = target
        assert ctx.principal.account is not None
        acct_id = ctx.principal.account.id
        if (
            missing := self._missing_resource(spec[0], params, target, ctx.store, acct_id)
        ) is not None:
            return missing
        if (saved := ctx.fixture(target, operation=spec[0])) is not None:
            return self._from_fixture(
                spec[0], ctx, params, target, saved.status, saved.body, acct_id
            )
        if (
            spec[5]
            and (hit := self._check_cache(spec[0], ctx, params, target, acct_id)) is not None
        ):
            return hit
        price_op, units = _price_spec(spec[0], params, target)
        charged = int(ctx.charge(price_op, units=units).credits) if price_op and units > 0 else 0
        rem = _rem(ctx.store, acct_id)
        if "charged-error" in target.lower():
            body = _obj(success=False, credits_remaining=rem, credits_charged=charged)
            body.update(error="scrape_failed", message="Upstream scrape failed after billing")
            return MockResponse(status=200, body=body)
        if spec[0] == "twitter.profile" and _str(params, "handle").lower().startswith(
            "nonexistent"
        ):
            body = _obj(success=True, credits_remaining=rem, credits_charged=charged)
            body.update(handle=_str(params, "handle"), userId=None, message="Account doesn't exist")
            return MockResponse(status=200, body=body)
        group, sub = spec[7].split(":", 1)
        payload = _GROUPS[group](sub, params, target)
        if spec[5] and not _is_true(params, "download_media") and not _no_cache(target):
            with ctx.store.state(self.name) as state:
                state.put(
                    _cache_key(spec[0], target, params),
                    _obj(cached_at=_iso_ms(ctx.store.now()), body=payload),
                )
        return MockResponse(
            200, _obj(success=True, credits_remaining=rem, credits_charged=charged, **payload)
        )

    def _from_fixture(
        self,
        op: str,
        ctx: OperationContext,
        params: Mapping[str, Any],
        target: str,
        status: int,
        body: Any,
        acct_id: str,
    ) -> MockResponse:
        if status != 200 or not isinstance(body, Mapping):
            return MockResponse(status=status, body=body)
        out = dict(body)
        if out.get("cached") is True:
            out.setdefault("success", True)
            out["credits_charged"] = 0
            out["credits_remaining"] = _rem(ctx.store, acct_id)
            return MockResponse(status=200, body=out)
        price_op, units = _price_spec(op, params, target)
        charged = int(ctx.charge(price_op, units=units).credits) if price_op and units > 0 else 0
        if "success" not in out:
            out["success"] = True
            out.setdefault("credits_charged", charged)
        out.setdefault("credits_remaining", _rem(ctx.store, acct_id))
        return MockResponse(status=200, body=out)

    def _check_cache(
        self, op: str, ctx: OperationContext, params: Mapping[str, Any], target: str, acct_id: str
    ) -> MockResponse | None:
        raw_age = _str(params, "cache_max_age")
        if not raw_age or _is_true(params, "download_media") or _no_cache(target):
            return None
        with ctx.store.state(self.name, write=False) as state:
            entry = state.get(_cache_key(op, target, params))
        if not isinstance(entry, dict) or not isinstance(entry.get("cached_at"), str):
            return None
        cached_at = datetime.fromisoformat(entry["cached_at"].replace("Z", "+00:00"))
        age = ctx.store.now().astimezone(UTC) - cached_at
        if timedelta(0) <= age <= timedelta(days=_CACHE_BUCKETS[raw_age]):
            rem = _rem(ctx.store, acct_id)
            out = _obj(success=True, credits_remaining=rem, credits_charged=0, **entry["body"])
            out.update(cached=True, cached_at=entry["cached_at"])
            return MockResponse(status=200, body=out)
        return None


PLUGIN = ScrapeCreatorsPlugin()
