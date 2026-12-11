"""Pure cache volatility heuristics, TTL clamping, guards, slicing, and provenance stamping."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, TypedDict, Unpack
from urllib.parse import urlsplit

from pydantic import AnyHttpUrl

from polyweb.infrastructure import cache_scrubber as scrub
from polyweb.models import cache as cm
from polyweb.models import contracts as ct
from polyweb.models import provider_options as po

_T = cm.CacheVolatilityTier
_H = cm.CacheHitTier
_P = cm.EffectiveCachePolicy
_C = cm.ClassificationResult
_S = ct.SearchResponse
_F = ct.FetchResponse
_RANK = {_T.REALTIME: 0, _T.DYNAMIC: 1, _T.SEMI_STATIC: 2, _T.EVERGREEN: 3}
_TIER_SPEC: dict[_T, tuple[str, float, str]] = {
    _T.REALTIME: ("live_or_recency_query", 0.92, "Realtime trigger."),
    _T.DYNAMIC: ("news_or_release", 0.84, "Dynamic news/release."),
    _T.EVERGREEN: ("reference_or_concept", 0.85, "Evergreen pattern."),
    _T.SEMI_STATIC: ("general_web", 0.72, "General web query."),
}
_WORD_SRC = {
    "news": "reuters.com apnews.com bloomberg.com cnbc.com bbc.com cnn.com "
    "theverge.com techcrunch.com wsj.com ft.com",
    "rt_hosts": "weather.com accuweather.com forecast.weather.gov",
    "ev_hosts": "wikipedia.org rfc-editor.org datatracker.ietf.org arxiv.org "
    "doi.org developer.mozilla.org",
    "rt_segs": "live liveblog live-updates realtime weather forecast quote ticker score scores",
    "dyn_segs": "news breaking changelog release releases status pricing feed latest",
    "ev_segs": "wiki rfc spec specification",
    "neg": "not without no disable disabled exclude except never non avoid",
    "live": "exa.category.news keenable.mode.realtime tinyfish.domain_type.news tavily.topic.news",
    "ranges": "brave.freshness firecrawl.tbs tavily.time_range you.freshness",
    "item": "cached cached_at age_seconds similarity matched_query",
    "pass_k": "ttl_seconds category etag model_inference_ms",
    "hit_k": "similarity matched_query estimated_savings_usd",
    "errnos": "econnrefused econnreset econnaborted etimedout eaddrinuse eaddrnotavail epipe "
    "ehostunreach ehostdown enetunreach enetdown enetreset eagain ewouldblock eacces eperm ebadf "
    "enoent eexist einval eisconn enotconn enomem enospc emfile enfile eproto eprotonosupport "
    "efault eintr ebusy erofs eloop enametoolong enotdir eisdir enotempty esrch echild edeadlk "
    "enosys eio enxio e2big enoexec enotsock edestaddrreq emsgsize eopnotsupp eafnosupport "
    "ealready einprogress",
}
_W = {k: frozenset(v.split()) for k, v in _WORD_SRC.items()}
_LIVE_T = tuple(s.split(".") for s in _W["live"])
_RNG_T = tuple(s.split(".") for s in _W["ranges"])
_RANGE_SRC = {
    _T.REALTIME: "h ph hour d pd day qdr:h qdr:d",
    _T.DYNAMIC: "w pw week qdr:w",
    _T.SEMI_STATIC: "m pm month y py year qdr:m qdr:y",
}
_RANGE_TIER = {k: t for t, s in _RANGE_SRC.items() for k in s.split()}
_PHRASE_SRC = {
    _T.REALTIME: "today|tonight|right now|breaking news|latest news|live score|stock price|"
    "share price|crypto price|bitcoin price|eth price|weather|forecast|temperature|current price|"
    "current time|exchange rate|live update|live updates|happening now|air quality index|"
    "market cap today",
    _T.DYNAMIC: "latest|recent|new release|changelog|release notes|pricing|outage|"
    "status page|benchmark|comparison|current version",
    _T.EVERGREEN: "what is|how does|how to implement|definition of|algorithm|theorem|formula|"
    "history of|difference between|big o|syntax|specification|design pattern|data structure",
}
_PHRASES = {t: tuple(f" {x} " for x in s.split("|")) for t, s in _PHRASE_SRC.items()}

# Shared linear-time O(N) patterns run on lowercased whitespace-collapsed text.
_VER_P = r"(?<![a-z0-9_.])v?\d{1,10}(?:\.\d{1,10}){1,5}"
_VER_RE = re.compile(_VER_P + r"(?:-[a-z0-9]{1,24}(?:\.[a-z0-9]{1,24}){0,4})?(?![a-z0-9_])")
_NUM_RE = re.compile(r"(?<![a-z0-9_.])\d+(?:\.\d+)?%?(?![a-z0-9_])")
_ERR_RE = re.compile(r"\b(?:0x[0-9a-f]{1,16}|http ?[45]\d{2}|[45]\d{2} error)\b")
_RFC_RE = re.compile(r"\brfc ?\d{1,6}\b")
_OP_RE = re.compile(r"\b(?:site|filetype|inurl|intitle|ext|define):\S+")


def _as_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _domain_matches(host: str, roots: frozenset[str]) -> bool:
    c = host.strip().rstrip(".").lower().removeprefix("www.")
    return bool(c) and (c in roots or any(c.endswith(f".{r}") for r in roots))


def _split_url(raw: str) -> tuple[str, str]:
    try:
        p = urlsplit(raw.strip())
    except ValueError:
        return "", ""
    return (p.hostname or "").rstrip(".").lower().removeprefix("www."), p.path.lower()


def _has_live_filter(opts: po.SearchProviderOptions) -> bool:
    srcs = opts.firecrawl.sources if opts.firecrawl and opts.firecrawl.sources else ()
    fc_news = any((s if isinstance(s, str) else s.type) == "news" for s in srcs)
    return fc_news or any(getattr(getattr(opts, p, None), f, None) == v for p, f, v in _LIVE_T)


def _provider_recency(opts: po.SearchProviderOptions | None) -> _T | None:
    if opts is None:
        return None
    if _has_live_filter(opts):
        return _T.REALTIME
    tiers: list[_T | None] = [
        _RANGE_TIER.get(v.strip().lower())
        for p, f in _RNG_T
        if isinstance(v := getattr(getattr(opts, p, None), f, None), str)
    ]
    tf_m, tv_d = getattr(opts.tinyfish, "recency_minutes", None), getattr(opts.tavily, "days", None)
    mins = [x for x in (tf_m, None if tv_d is None else tv_d * 1440) if x is not None]
    if mins:
        m = min(mins)
        tiers.append(_T.REALTIME if m <= 1440 else _T.DYNAMIC if m <= 10_080 else _T.SEMI_STATIC)
    return min((t for t in tiers if t is not None), key=_RANK.__getitem__, default=None)


def has_tight_recency_filter(request: ct.SearchRequest) -> bool:
    """Return whether ``request`` carries a provider filter requiring realtime bypass."""
    return _provider_recency(request.provider_options) is _T.REALTIME


def ttl_for_volatility(category: _T, policy: _P, *, base_ttl_seconds: int | None = None) -> int:
    """Resolve monotonic non-negative TTL for ``category`` (REALTIME is always 0)."""
    tier = _T(category)
    base = max(0, policy.cache_ttl_seconds if base_ttl_seconds is None else base_ttl_seconds)
    if not policy.cache_enabled or tier is _T.REALTIME or base == 0:
        return 0
    if tier is _T.DYNAMIC:
        return min(base, max(0, policy.cache_ttl_dynamic_seconds))
    return max(base, max(0, policy.cache_ttl_evergreen_seconds)) if tier is _T.EVERGREEN else base


def resolve_search_ttl(
    category: _T,
    *,
    policy: _P,
    time_range: str | None = None,
    request: ct.SearchRequest | None = None,
    caller_max_age_seconds: int | None = None,
) -> int:
    """Resolve search TTL with REALTIME=0, time_range tightening, and optional max-age clamp."""
    tr = _RANGE_TIER.get(time_range.strip().lower()) if time_range else None
    req = _provider_recency(request.provider_options) if request is not None else None
    tier = min((t for t in (_T(category), tr, req) if t is not None), key=_RANK.__getitem__)
    ttl = ttl_for_volatility(tier, policy)
    return ttl if caller_max_age_seconds is None else min(ttl, max(0, caller_max_age_seconds))


def resolve_fetch_ttl(
    category: _T = _T.SEMI_STATIC, *, policy: _P, caller_max_age_seconds: int | None = None
) -> int:
    """Resolve fetch TTL with REALTIME=0 and optional caller max-age clamping."""
    ttl = ttl_for_volatility(category, policy, base_ttl_seconds=policy.fetch_cache_ttl_seconds)
    return ttl if caller_max_age_seconds is None else min(ttl, max(0, caller_max_age_seconds))


def is_entry_fresh(
    *,
    created_at: datetime,
    expires_at: datetime,
    now: datetime,
    caller_max_age_seconds: int | None = None,
) -> bool:
    """Return whether a cached entry is unexpired and within ``caller_max_age_seconds``."""
    c, e, n, cap = _as_utc(created_at), _as_utc(expires_at), _as_utc(now), caller_max_age_seconds
    return c < e and n < e and (cap is None or (cap > 0 and (n - c).total_seconds() <= cap))


def _cls(tier: _T, policy: _P, sub: str | None = None, base: int | None = None) -> _C:
    d_sub, conf, reason = _TIER_SPEC[tier]
    ttl = ttl_for_volatility(tier, policy, base_ttl_seconds=base)
    d: dict[str, Any] = {"category": tier, "sub_category": sub or d_sub, "reason": reason}
    d |= {"recommended_ttl_seconds": ttl, "confidence": conf, "cacheable": ttl > 0}
    return _C.model_validate(d | {"source": cm.ClassifierBackendKind.HEURISTIC})


def _signal_tier(dates: Sequence[datetime], doms: Sequence[str], now: datetime | None) -> _T | None:
    if not dates and not doms:
        return None
    ref, utc = _as_utc(now) if now is not None else datetime.now(UTC), [_as_utc(dt) for dt in dates]
    brk = sum(d >= ref - timedelta(hours=2) for d in utc)
    rec = sum(d >= ref - timedelta(days=3) for d in utc)
    news = sum(_domain_matches(dom, _W["news"]) for dom in doms)
    if brk >= 2 or (brk >= 1 and news >= 2):
        return _T.REALTIME
    return _T.DYNAMIC if rec >= 2 or news >= 2 else None


def classify_query_heuristic(
    query: str,
    *,
    policy: _P,
    tight_recency: bool = False,
    published_dates: Sequence[datetime] = (),
    result_domains: Sequence[str] = (),
    now: datetime | None = None,
) -> _C:
    """Canonical sub-millisecond deterministic query volatility classifier (REALTIME = TTL 0)."""
    lo = " ".join(query.split()).lower()
    pad = f" {re.sub(r'[^a-z0-9]+', ' ', lo)} "
    sig = _signal_tier(published_dates, result_domains, now)
    if tight_recency or any(p in pad for p in _PHRASES[_T.REALTIME]):
        return _cls(_T.REALTIME, policy)
    if sig is _T.REALTIME:
        return _cls(_T.REALTIME, policy, "breaking_results")
    best_yr = re.search(r"\bbest(?: [a-z0-9_-]{1,24}){1,4} 202\d\b", lo)
    if sig is _T.DYNAMIC or any(p in pad for p in _PHRASES[_T.DYNAMIC]) or best_yr:
        return _cls(_T.DYNAMIC, policy)
    ev = any(p in pad for p in _PHRASES[_T.EVERGREEN]) or bool(_RFC_RE.search(lo))
    return _cls(_T.EVERGREEN if ev else _T.SEMI_STATIC, policy)


def refine_volatility_from_results(
    initial: _C, response: _S, *, policy: _P, now: datetime | None = None
) -> _C:
    """Monotonically tighten volatility from fetched results before miss logging (REG-07)."""
    if initial.category is _T.REALTIME:
        return initial.model_copy(update={"recommended_ttl_seconds": 0, "cacheable": False})
    dates = [r.published_at for r in response.results if r.published_at is not None]
    sig = _signal_tier(dates, [_split_url(str(r.url))[0] for r in response.results], now)
    if sig is not None and _RANK[sig] < _RANK[initial.category]:
        sub = "breaking_results" if sig is _T.REALTIME else "news_or_recent_results"
        upd = {"confidence": max(initial.confidence, _TIER_SPEC[sig][1]), "source": initial.source}
        return _cls(sig, policy, sub).model_copy(update=upd)
    ceil = ttl_for_volatility(initial.category, policy)
    ttl = min(initial.recommended_ttl_seconds, ceil) if initial.cacheable else 0
    return initial.model_copy(update={"recommended_ttl_seconds": ttl, "cacheable": ttl > 0})


def classify_fetch_url_volatility(url: str | AnyHttpUrl, *, policy: _P) -> _C:
    """Classify fetch URL volatility deterministically with ``REALTIME -> TTL 0``."""
    host, path = _split_url(str(url))
    dm, s = _domain_matches, set(path.strip("/").split("/"))
    if dm(host, _W["rt_hosts"]) or s & _W["rt_segs"]:
        tier = _T.REALTIME
    elif dm(host, _W["news"]) or host.startswith(("status.", "news.")) or s & _W["dyn_segs"]:
        tier = _T.DYNAMIC
    else:
        ev = dm(host, _W["ev_hosts"]) or bool(s & _W["ev_segs"] or _RFC_RE.search(path))
        tier = _T.EVERGREEN if ev else _T.SEMI_STATIC
    return _cls(tier, policy, base=policy.fetch_cache_ttl_seconds)


def _lexical_sig(query: str) -> tuple[frozenset[str], ...]:
    lo = " ".join(query.split()).lower()
    fa, fs, e = re.findall, frozenset[str], frozenset[str]()
    w = fs(fa(r"[a-z][a-z0-9]+", lo))
    errs = _ERR_RE.findall(lo) if any(k in lo for k in ("0x", "http", "error")) else []
    toks = (*errs, *fa(r"\berr_[a-z0-9_]{1,40}\b", lo), *(w & _W["errnos"]))
    nums = fs(_NUM_RE.findall(_ERR_RE.sub(" ", lo) if errs else lo))
    ver = fs(_VER_RE.findall(lo)) if "." in lo else e
    quot = fs(m.strip() for m in fa(r'"([^"]+)"', lo)) if '"' in lo else e
    ops = fs(_OP_RE.findall(lo)) if ":" in lo else e
    yrs, cves = fs(fa(r"\b(?:19|20)\d{2}\b", lo)), fs(fa(r"\bcve-\d{4}-\d{4,7}\b", lo))
    return (ver, yrs, cves, fs(m.replace(" ", "") for m in toks), nums, quot, ops, w & _W["neg"])


def passes_lexical_entity_guard(incoming_query: str, cached_query: str) -> bool:
    """Stage 2 deterministic guard blocking version/CVE/number/operator/negation false hits."""
    return _lexical_sig(incoming_query) == _lexical_sig(cached_query)


def _ttl_and_usage_ok(usage: ct.UsageEvent | None, ttl_seconds: int | None) -> bool:
    ttl_ok = ttl_seconds is None or ttl_seconds > 0
    return ttl_ok and (usage is None or usage.status is not ct.UsageStatus.FAILURE)


def _item_cacheable(item: ct.SearchResult) -> bool:
    t, sn = item.title, item.snippet
    s = sn if sn.strip() else t
    bad = scrub.detect_sensitive_url(str(item.url)) or scrub.detect_sensitive_items((t, sn))
    return not (bad or (s.strip() and scrub.detect_soft_block_content(s, title=t)))


def is_cacheable_search_response(response: _S, *, ttl_seconds: int | None = None) -> bool:
    """Reject TTL<=0, empty, failed, soft-blocked, or sensitive search payloads."""
    r = response
    failed_wf = bool(r.waterfall) and all(step.status != "success" for step in r.waterfall)
    if not r.results or not _ttl_and_usage_ok(r.usage, ttl_seconds) or failed_wf:
        return False
    return not scrub.detect_sensitive_text(r.query) and all(_item_cacheable(x) for x in r.results)


def is_cacheable_fetch_response(response: _F, *, ttl_seconds: int | None = None) -> bool:
    """Reject TTL<=0, failed, empty, soft-blocked, or sensitive fetch payloads."""
    if not _ttl_and_usage_ok(response.usage, ttl_seconds):
        return False
    u, t, c = str(response.document.url), response.document.title, response.document.content
    bad = scrub.detect_soft_block_content(c, title=t) or scrub.detect_sensitive_url(u)
    return not (bad or scrub.detect_sensitive_items((t or "", c[:65_536])))


def slice_search_response(response: _S, *, limit: int) -> _S:
    """Return a non-mutating copy of ``response`` sliced to ``limit`` results."""
    if limit < 0:
        raise ValueError("limit must be non-negative")
    sliced = [item.model_copy(deep=True) for item in response.results[:limit]]
    upd: dict[str, Any] = {"results": sliced}
    if response.cache is not None:
        n = sum(bool(item.cache and item.cache.cached) for item in sliced)
        counts = {"cached_item_count": n, "live_item_count": len(sliced) - n}
        upd["cache"] = response.cache.model_copy(update=counts)
    return response.model_copy(deep=True, update=upd)


def slice_fetch_response(response: _F, *, max_chars: int | None) -> _F:
    """Return a non-mutating copy of ``response`` truncated to ``max_chars`` if requested."""
    if max_chars is not None and max_chars < 0:
        raise ValueError("max_chars must be non-negative")
    doc = response.document
    if max_chars is None or len(doc.content) <= max_chars:
        return response.model_copy(deep=True)
    upd = {"content": doc.content[:max_chars], "metadata": {**doc.metadata, "truncated": True}}
    new_doc = doc.model_copy(deep=True, update=upd)
    return response.model_copy(deep=True, update={"document": new_doc})


class _StampOpts(TypedDict, total=False):
    cached_at: datetime | None
    ttl_seconds: int | None
    category: _T | None
    similarity: float | None
    matched_query: str | None
    estimated_savings_usd: Decimal | None
    bypass_reason: str | None
    etag: str | None
    model_inference_ms: float | None
    cache_mode: cm.CacheMode | None


def _validate_provenance(cached: bool, tier: _H, mode: cm.CacheMode | None) -> None:
    if mode is cm.CacheMode.LIVE and cached:
        raise ValueError("cache_mode=LIVE cannot stamp a cached hit")
    if cached == (tier in {_H.MISS, _H.BYPASS}):
        raise ValueError(f"cached={cached} requires {'hit' if cached else 'MISS or BYPASS'} tier")


def _build_provenance(
    cached: bool, tier: _H, now: datetime, counts: tuple[int, int], opts: Mapping[str, Any]
) -> cm.ResponseCacheInfo:
    mode = opts.get("cache_mode")
    _validate_provenance(cached, tier, mode)
    hit: Mapping[str, Any] = opts if cached else {}
    at = _as_utc(hit["cached_at"]) if hit.get("cached_at") is not None else None
    age = cm.compute_age_seconds(at, _as_utc(now)) if at is not None else None
    live = "cache_mode_live" if mode is cm.CacheMode.LIVE and tier is _H.BYPASS else None
    d = {k: opts.get(k) for k in _W["pass_k"]} | {k: hit.get(k) for k in _W["hit_k"]}
    d |= {"cached": cached, "tier": tier, "cached_at": at, "age_seconds": age}
    d |= {"cached_item_count": counts[0], "live_item_count": counts[1]}
    d["bypass_reason"] = None if cached else (opts.get("bypass_reason") or live)
    return cm.ResponseCacheInfo.model_validate(d)


def stamp_search_cache_info(
    response: _S, *, cached: bool, tier: _H, now: datetime, **opts: Unpack[_StampOpts]
) -> _S:
    """Attach response-level and per-item cache provenance without mutating ``response``."""
    n = len(response.results)
    resp = _build_provenance(cached, tier, now, (n, 0) if cached else (0, n), opts)
    extra = {"tier": tier if cached else None, "category": resp.category if cached else None}
    item = cm.ItemCacheInfo.model_validate(resp.model_dump(include=set(_W["item"])) | extra)
    stamped = [r.model_copy(deep=True, update={"cache": item}) for r in response.results]
    return response.model_copy(deep=True, update={"results": stamped, "cache": resp})


def stamp_fetch_cache_info(
    response: _F, *, cached: bool, tier: _H, now: datetime, **opts: Unpack[_StampOpts]
) -> _F:
    """Attach response-level cache provenance to a ``FetchResponse`` without mutating it."""
    resp = _build_provenance(cached, tier, now, (1, 0) if cached else (0, 1), opts)
    return response.model_copy(deep=True, update={"cache": resp})
