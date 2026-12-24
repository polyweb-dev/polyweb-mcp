"""Pure ScrapeCreators caching rules: canonical aliases, freshness, and provenance checks.

Performs zero I/O. Implements project-scoped key canonicalization, L2 semantic
gating, route-volatility TTL resolution, the parent upstream ``cache_max_age``
selection algorithm, strict origin-timestamp anchoring, and SEC-06 structured
response verification.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from polyweb.adapters._scrapecreators_support import canonicalize_public_url
from polyweb.infrastructure.trace_payloads import _request_targets_scrapecreators
from polyweb.models.cache import (
    CacheMode,
    CacheVolatilityTier,
    ClassificationResult,
    ClassifierBackendKind,
    EffectiveCachePolicy,
    UpstreamCacheObservation,
)
from polyweb.models.contracts import FetchRequest, FetchResponse, SearchRequest, SearchResponse
from polyweb.models.provider_names import ProviderName
from polyweb.models.scrapecreators.descriptor import (
    ScrapeCreatorsCacheMaxAge,
    ScrapeCreatorsRouteDescriptor,
    ScrapeCreatorsVolatility,
)
from polyweb.models.scrapecreators.inventory import ROUTE_BY_ID
from polyweb.models.scrapecreators.options import (
    ScrapeCreatorsFetchOptions,
    ScrapeCreatorsSearchOptions,
    resolve_fetch_route,
    resolve_search_route,
)

SCRAPECREATORS_PROVIDER: Final[str] = ProviderName.SCRAPECREATORS.value
SCRAPECREATORS_SEARCH_MAX_TTL_SECONDS: Final[int] = 900

SCRAPECREATORS_CACHE_MAX_AGE_SECONDS: Final[dict[ScrapeCreatorsCacheMaxAge, int]] = {
    "1d": 86_400,
    "3d": 259_200,
    "7d": 604_800,
    "14d": 1_209_600,
    "30d": 2_592_000,
}

_ORDERED_CACHE_BUCKETS: Final[tuple[tuple[ScrapeCreatorsCacheMaxAge, int], ...]] = (
    ("30d", 2_592_000),
    ("14d", 1_209_600),
    ("7d", 604_800),
    ("3d", 259_200),
    ("1d", 86_400),
)

SCRAPECREATORS_FETCH_VOLATILITY_DEFAULTS: Final[
    dict[ScrapeCreatorsVolatility, tuple[CacheVolatilityTier, int]]
] = {
    "realtime": (CacheVolatilityTier.REALTIME, 0),
    "feed": (CacheVolatilityTier.DYNAMIC, 1_800),
    "comments": (CacheVolatilityTier.DYNAMIC, 3_600),
    "profile": (CacheVolatilityTier.SEMI_STATIC, 86_400),
    "post": (CacheVolatilityTier.SEMI_STATIC, 259_200),
    "link_in_bio": (CacheVolatilityTier.EVERGREEN, 604_800),
    "transcript": (CacheVolatilityTier.EVERGREEN, 2_592_000),
    "search": (CacheVolatilityTier.DYNAMIC, SCRAPECREATORS_SEARCH_MAX_TTL_SECONDS),
}

_HOST_ALIASES: Final[dict[str, str]] = {
    "twitter.com": "x.com",
    "www.twitter.com": "x.com",
    "mobile.twitter.com": "x.com",
    "m.twitter.com": "x.com",
    "www.x.com": "x.com",
    "mobile.x.com": "x.com",
    "youtube.com": "www.youtube.com",
    "m.youtube.com": "www.youtube.com",
    "music.youtube.com": "www.youtube.com",
    "reddit.com": "www.reddit.com",
    "old.reddit.com": "www.reddit.com",
    "np.reddit.com": "www.reddit.com",
    "m.reddit.com": "www.reddit.com",
    "tiktok.com": "www.tiktok.com",
    "m.tiktok.com": "www.tiktok.com",
    "instagram.com": "www.instagram.com",
    "m.instagram.com": "www.instagram.com",
    "fb.com": "www.facebook.com",
    "www.fb.com": "www.facebook.com",
    "instagr.am": "www.instagram.com",
    "www.instagr.am": "www.instagram.com",
    "facebook.com": "www.facebook.com",
    "m.facebook.com": "www.facebook.com",
    "mbasic.facebook.com": "www.facebook.com",
    "web.facebook.com": "www.facebook.com",
    "threads.net": "www.threads.com",
    "www.threads.net": "www.threads.com",
    "threads.com": "www.threads.com",
    "telegram.me": "t.me",
    "www.t.me": "t.me",
    "snapchat.com": "www.snapchat.com",
    "linkedin.com": "www.linkedin.com",
    "m.linkedin.com": "www.linkedin.com",
    "www.github.com": "github.com",
    "www.bsky.app": "bsky.app",
    "twitch.tv": "www.twitch.tv",
    "m.twitch.tv": "www.twitch.tv",
    "pinterest.com": "www.pinterest.com",
    "www.truthsocial.com": "truthsocial.com",
    "www.linktr.ee": "linktr.ee",
    "www.komi.io": "komi.io",
    "www.pillar.io": "pillar.io",
    "www.lnk.bio": "lnk.bio",
    "www.link.me": "link.me",
}

for _host in (
    "soundcloud.com",
    "kwai.com",
    "cosmos.so",
    "flickr.com",
    "kick.com",
    "rumble.com",
    "amazon.com",
    "amazon.ca",
    "amazon.co.uk",
    "amazon.de",
):
    _HOST_ALIASES.update({f"www.{_host}": _host, f"m.{_host}": _host})

_LOWERCASE_FIRST_SEG_HOSTS: Final[frozenset[str]] = frozenset(
    {
        "x.com",
        "www.tiktok.com",
        "www.threads.com",
        "www.twitch.tv",
        "truthsocial.com",
        "linktr.ee",
        "komi.io",
        "pillar.io",
        "lnk.bio",
        "link.me",
    }
)

_RECENCY_REALTIME: Final[frozenset[str]] = frozenset(
    {
        "h",
        "hour",
        "last-hour",
        "last_hour",
        "past_hour",
        "past-hour",
        "d",
        "day",
        "today",
        "last-day",
        "last_day",
        "24h",
        "last-24-hours",
        "past_24_hours",
        "live",
    }
)
_RECENCY_DYNAMIC: Final[frozenset[str]] = frozenset(
    {"w", "week", "last-week", "last_week", "this-week", "this_week", "7d"}
)
_RECENCY_SEMI_STATIC: Final[frozenset[str]] = frozenset(
    {
        "m",
        "month",
        "last-month",
        "last_month",
        "this-month",
        "this_month",
        "30d",
        "y",
        "year",
        "last-year",
        "last_year",
    }
)
_DYNAMIC_SORTS: Final[frozenset[str]] = frozenset({"latest", "new", "newest", "recent", "date"})
_RECENCY_TIER_MAP: Final[dict[str, CacheVolatilityTier]] = {
    **dict.fromkeys(_RECENCY_SEMI_STATIC, CacheVolatilityTier.SEMI_STATIC),
    **dict.fromkeys(_RECENCY_DYNAMIC, CacheVolatilityTier.DYNAMIC),
    **dict.fromkeys(_RECENCY_REALTIME, CacheVolatilityTier.REALTIME),
}
_TIER_RANK: Final[dict[CacheVolatilityTier, int]] = {
    CacheVolatilityTier.REALTIME: 0,
    CacheVolatilityTier.DYNAMIC: 1,
    CacheVolatilityTier.SEMI_STATIC: 2,
}
_SEARCH_NON_SEMANTIC_FIELDS: Final[tuple[str, ...]] = tuple(
    name
    for name in ScrapeCreatorsSearchOptions.model_fields
    if name not in {"platform", "resource"}
)

type OriginTimestampStatus = Literal["valid_fresh", "stale", "missing", "invalid", "future"]


@dataclass(frozen=True, slots=True)
class UpstreamOriginCheck:
    """Result of validating an upstream ``cached_at`` timestamp against TTL and clock."""

    status: OriginTimestampStatus
    cached_at: datetime | None = None
    expires_at: datetime | None = None

    @property
    def can_store_locally(self) -> bool:
        return self.status == "valid_fresh" and self.cached_at is not None


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _is_scrapecreators_token(token: str) -> bool:
    return token == SCRAPECREATORS_PROVIDER or token.startswith(f"{SCRAPECREATORS_PROVIDER}:")


def _split_provider_key(provider_key: str) -> tuple[str, list[str]]:
    cleaned = provider_key.strip()
    if not cleaned:
        return "", []
    for prefix in ("auto:", "require:", "fanout:"):
        if cleaned.startswith(prefix):
            return prefix, [tok for tok in cleaned[len(prefix) :].split(",") if tok]
    return "", [cleaned]


def provider_key_has_scrapecreators(provider_key: str) -> bool:
    """Return whether a resolved cache ``provider_key`` contains any ScrapeCreators token."""
    _, tokens = _split_provider_key(provider_key)
    return any(_is_scrapecreators_token(tok) for tok in tokens)


def provider_key_includes_scrapecreators(provider_key: str) -> bool:
    """Return whether a resolved cache ``provider_key`` routes exclusively to ScrapeCreators."""
    _, tokens = _split_provider_key(provider_key)
    return bool(tokens) and all(_is_scrapecreators_token(tok) for tok in tokens)


def shared_account_provider_key(provider_key: str) -> str:
    """Strip per-project ``scrapecreators:<binding_id>`` tokens for mixed ``account:`` hashes."""
    prefix, tokens = _split_provider_key(provider_key)
    if not prefix or not tokens:
        return provider_key.strip()
    if all(_is_scrapecreators_token(tok) for tok in tokens) or not any(
        _is_scrapecreators_token(tok) for tok in tokens
    ):
        return provider_key.strip()
    normalized = sorted(
        {SCRAPECREATORS_PROVIDER if _is_scrapecreators_token(tok) else tok for tok in tokens}
    )
    return f"{prefix}{','.join(normalized)}"


def request_uses_scrapecreators(
    request: SearchRequest | FetchRequest, *, provider_key: str = ""
) -> bool:
    """Return whether ``request`` explicitly targets or resolved exclusively to ScrapeCreators."""
    if provider_key.strip():
        return provider_key_includes_scrapecreators(provider_key)
    if request.routing.providers:
        return set(request.routing.providers) == {SCRAPECREATORS_PROVIDER}
    return _request_targets_scrapecreators(request)


def scrapecreators_cache_max_age_seconds(opts: ScrapeCreatorsFetchOptions | None) -> int | None:
    """Convert caller ``scrapecreators.cache_max_age`` bucket into whole seconds."""
    if opts is None or opts.cache_max_age is None:
        return None
    return SCRAPECREATORS_CACHE_MAX_AGE_SECONDS[opts.cache_max_age]


def _canonicalize_youtube(
    host: str, segs: list[str], query_pairs: list[tuple[str, str]]
) -> tuple[str, list[str], list[tuple[str, str]]]:
    if host in {"youtu.be", "www.youtube.com"}:
        query_pairs = [(k, v) for k, v in query_pairs if k.lower() != "si"]
    if host == "youtu.be" and segs:
        return "www.youtube.com", ["watch"], [("v", segs[0]), *query_pairs]
    if host == "www.youtube.com" and segs and segs[0].startswith("@"):
        return host, [segs[0].lower(), *segs[1:]], query_pairs
    return host, segs, query_pairs


def _canonicalize_reddit(segs: list[str]) -> list[str]:
    if len(segs) < 2:
        return segs
    head = segs[0].lower()
    if head in {"u", "user"}:
        return ["user", segs[1].lower(), *segs[2:]]
    if head == "r":
        return ["r", segs[1].lower(), *segs[2:]]
    return segs


def _canonicalize_snapchat(host: str, segs: list[str]) -> tuple[str, list[str]]:
    if host == "story.snapchat.com" and len(segs) >= 2 and segs[0].lower() == "s":
        return "www.snapchat.com", ["add", segs[1].lstrip("@").lower()]
    if host == "www.snapchat.com" and segs:
        head = segs[0].lower()
        if head in {"add", "u"} and len(segs) >= 2:
            return host, ["add", segs[1].lstrip("@").lower()]
        if segs[0].startswith("@") and len(segs[0]) > 1:
            return host, ["add", segs[0].lstrip("@").lower()]
    return host, segs


def _canonicalize_telegram(segs: list[str]) -> list[str]:
    if len(segs) >= 2 and segs[0].lower() == "s":
        return [segs[1].lstrip("@").lower(), *segs[2:]]
    if segs:
        return [segs[0].lstrip("@").lower(), *segs[1:]]
    return segs


def _canonicalize_instagram(segs: list[str]) -> list[str]:
    return [segs[0].lower()] if len(segs) == 1 else segs


def _canonicalize_github(segs: list[str]) -> list[str]:
    return [s.lower() for s in segs[:2]] + segs[2:] if segs else segs


def _canonicalize_linkedin(segs: list[str]) -> list[str]:
    return [segs[0].lower(), segs[1].lower(), *segs[2:]] if len(segs) >= 2 else segs


def _canonicalize_bluesky(segs: list[str]) -> list[str]:
    if len(segs) >= 2 and segs[0].lower() == "profile":
        return ["profile", segs[1].lower(), *segs[2:]]
    return segs


_SEG_CANONICALIZERS: Final[dict[str, Callable[[list[str]], list[str]]]] = {
    "www.reddit.com": _canonicalize_reddit,
    "t.me": _canonicalize_telegram,
    "www.instagram.com": _canonicalize_instagram,
    "github.com": _canonicalize_github,
    "www.linkedin.com": _canonicalize_linkedin,
    "bsky.app": _canonicalize_bluesky,
}


def _canonicalize_host_path(
    host: str, segs: list[str], query_pairs: list[tuple[str, str]]
) -> tuple[str, list[str], list[tuple[str, str]]]:
    host = _HOST_ALIASES.get(host, host)
    if host in {"youtu.be", "www.youtube.com"}:
        return _canonicalize_youtube(host, segs, query_pairs)
    if host in {"story.snapchat.com", "www.snapchat.com"}:
        host, segs = _canonicalize_snapchat(host, segs)
        return host, segs, query_pairs
    if (fn := _SEG_CANONICALIZERS.get(host)) is not None:
        return host, fn(segs), query_pairs
    if host in _LOWERCASE_FIRST_SEG_HOSTS and segs:
        first = segs[0].lower().lstrip("@") if host == "x.com" else segs[0].lower()
        return host, [first, *segs[1:]], query_pairs
    return host, segs, query_pairs


def canonicalize_scrapecreators_fetch_url(url: str) -> str:
    """Canonicalize ScrapeCreators platform URL aliases into one deterministic L3 cache key URL."""
    raw = str(url).strip()
    try:
        cleaned = canonicalize_public_url(raw)
        parsed = urlsplit(cleaned)
    except ValueError:
        return raw
    host = (parsed.hostname or "").lower()
    if not host:
        return cleaned
    segs = [seg for seg in parsed.path.split("/") if seg]
    query_pairs = parse_qsl(parsed.query, keep_blank_values=False)
    canon_host, canon_segs, canon_query = _canonicalize_host_path(host, segs, query_pairs)
    scheme = parsed.scheme.lower()
    default_port = 80 if scheme == "http" else 443
    netloc = canon_host if parsed.port in (None, default_port) else f"{canon_host}:{parsed.port}"
    path = f"/{'/'.join(canon_segs)}" if canon_segs else "/"
    query = urlencode(sorted(canon_query))
    return urlunsplit((scheme, netloc, path, query, ""))


def resolve_scrapecreators_fetch_descriptor(
    request: FetchRequest,
) -> ScrapeCreatorsRouteDescriptor | None:
    """Resolve the ScrapeCreators Fetch route descriptor purely, returning ``None`` if invalid."""
    opts = request.provider_options.scrapecreators if request.provider_options is not None else None
    try:
        return resolve_fetch_route(str(request.url), opts)
    except ValueError:
        return None


def resolve_scrapecreators_search_descriptor(
    request: SearchRequest,
) -> ScrapeCreatorsRouteDescriptor | None:
    """Resolve the ScrapeCreators Search route descriptor purely, returning ``None`` if invalid."""
    opts = request.provider_options.scrapecreators if request.provider_options is not None else None
    try:
        return resolve_search_route(opts)
    except ValueError:
        return None


def normalize_scrapecreators_profile_options(
    cleaned_provider_options: dict[str, Any],
    request: SearchRequest | FetchRequest,
) -> tuple[dict[str, Any], str | None]:
    """Normalize ScrapeCreators options for cache keys, preserving route, cursor, geo, and flags."""
    descriptor = (
        resolve_scrapecreators_search_descriptor(request)
        if isinstance(request, SearchRequest)
        else resolve_scrapecreators_fetch_descriptor(request)
    )
    route_id = descriptor.route_id if descriptor is not None else None
    sc_opts = cleaned_provider_options.get(SCRAPECREATORS_PROVIDER)
    if not isinstance(sc_opts, dict):
        return cleaned_provider_options, route_id
    updated_sc = {
        k: (v.strip().lstrip("@").lower() if k == "handle" and isinstance(v, str) else v)
        for k, v in sc_opts.items()
        if k not in {"platform", "resource"}
    }
    updated = {k: v for k, v in cleaned_provider_options.items() if k != SCRAPECREATORS_PROVIDER}
    if updated_sc:
        updated[SCRAPECREATORS_PROVIDER] = updated_sc
    return updated, route_id


def scrapecreators_disables_semantic_lookup(
    request: SearchRequest, *, provider_key: str = ""
) -> bool:
    """Disable L2 semantic matching for paginated, geo, or resource-specific ScrapeCreators."""
    if not request_uses_scrapecreators(request, provider_key=provider_key):
        return False
    if request.country_code is not None or request.language is not None:
        return True
    sc = request.provider_options.scrapecreators if request.provider_options is not None else None
    if sc is None:
        return False
    if sc.platform != "google" or sc.resource not in (None, "search"):
        return True
    return any(getattr(sc, field) is not None for field in _SEARCH_NON_SEMANTIC_FIELDS)


def scrapecreators_search_recency_tier(
    opts: ScrapeCreatorsSearchOptions | None,
) -> CacheVolatilityTier | None:
    """Return volatility tier tightened by ScrapeCreators search recency/sort filters."""
    if opts is None:
        return None
    raw_fields = (opts.date_posted, opts.upload_date, opts.timeframe, opts.date_listed)
    tiers = [
        tier
        for raw in raw_fields
        if raw is not None and (tier := _RECENCY_TIER_MAP.get(raw.strip().lower())) is not None
    ]
    if opts.sort_by is not None and opts.sort_by.strip().lower() in _DYNAMIC_SORTS:
        tiers.append(CacheVolatilityTier.DYNAMIC)
    return min(tiers, key=_TIER_RANK.__getitem__) if tiers else None


def classify_scrapecreators_fetch_volatility(
    request: FetchRequest, *, policy: EffectiveCachePolicy
) -> ClassificationResult | None:
    """Classify ScrapeCreators Fetch route volatility bounded by provider-specific TTL policy."""
    descriptor = resolve_scrapecreators_fetch_descriptor(request)
    if descriptor is None or descriptor.primitive != "fetch":
        return None
    tier, default_ttl = SCRAPECREATORS_FETCH_VOLATILITY_DEFAULTS[descriptor.freshness.volatility]
    policy_cap = min(policy.scrapecreators_fetch_cache_ttl_seconds, default_ttl)
    if (
        not policy.cache_enabled
        or policy.fetch_cache_ttl_seconds <= 0
        or policy.scrapecreators_fetch_cache_ttl_seconds <= 0
        or tier is CacheVolatilityTier.REALTIME
    ):
        ttl = 0
    else:
        ttl = max(0, policy_cap)
    return ClassificationResult(
        category=tier,
        sub_category=f"scrapecreators:{descriptor.freshness.volatility}",
        recommended_ttl_seconds=ttl,
        confidence=0.95,
        source=ClassifierBackendKind.HEURISTIC,
        reason=f"ScrapeCreators route {descriptor.route_id} ({descriptor.freshness.volatility}).",
        cacheable=ttl > 0,
    )


def select_upstream_cache_max_age(
    descriptor: ScrapeCreatorsRouteDescriptor | None,
    *,
    policy: EffectiveCachePolicy,
    cache_mode: CacheMode,
    effective_ttl_seconds: int,
    caller_max_age_seconds: int | None = None,
    download_media: bool = False,
) -> ScrapeCreatorsCacheMaxAge | None:
    """Select the largest safe ScrapeCreators ``cache_max_age`` bucket within budget, or omit.

    Parent algorithm:
    - Requires caching enabled, admin opt-in (``scrapecreators_upstream_cache_enabled``),
      ``CacheMode.AUTO``, an enabled Fetch route with ``supports_cache_max_age=True``,
      and ``download_media=False``.
    - Sets budget to ``effective_ttl_seconds`` if caller max age is absent, else
      ``min(effective_ttl_seconds, caller_max_age_seconds)``, preserving explicit zero.
    - Chooses the largest of ``1d``, ``3d``, ``7d``, ``14d``, ``30d`` within budget;
      omits (returns ``None``) when budget < ``1d`` (e.g. ``0`` or ``12h``).
    """
    if (
        descriptor is None
        or not policy.cache_enabled
        or not policy.scrapecreators_upstream_cache_enabled
        or cache_mode is not CacheMode.AUTO
        or descriptor.primitive != "fetch"
        or descriptor.exposure != "enabled"
        or not descriptor.freshness.supports_cache_max_age
        or download_media
    ):
        return None
    if caller_max_age_seconds == 0 or effective_ttl_seconds <= 0:
        return None
    budget = (
        effective_ttl_seconds
        if caller_max_age_seconds is None
        else min(effective_ttl_seconds, caller_max_age_seconds)
    )
    if budget < SCRAPECREATORS_CACHE_MAX_AGE_SECONDS["1d"]:
        return None
    for bucket, seconds in _ORDERED_CACHE_BUCKETS:
        if seconds <= budget:
            return bucket
    return None


def is_confirmed_upstream_hit(obs: UpstreamCacheObservation | None) -> bool:
    """Return True only for confirmed 0-credit upstream cache hits (F04 separation)."""
    return obs is not None and obs.cached is True and obs.credits_charged == 0


def validate_upstream_origin_timestamp(
    obs: UpstreamCacheObservation,
    *,
    now: datetime,
    effective_ttl_seconds: int,
    caller_max_age_seconds: int | None = None,
) -> UpstreamOriginCheck:
    """Validate upstream ``cached_at`` and anchor local expiry strictly to the origin."""
    if obs.cached_at_malformed:
        return UpstreamOriginCheck(status="invalid")
    if not obs.cached_at_raw:
        return UpstreamOriginCheck(status="missing")
    raw = obs.cached_at_raw.strip()
    iso_text = f"{raw[:-1]}+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        parsed = datetime.fromisoformat(iso_text)
    except (ValueError, OverflowError):
        return UpstreamOriginCheck(status="invalid")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return UpstreamOriginCheck(status="invalid")
    origin_utc, now_utc = parsed.astimezone(UTC), _as_utc(now)
    if origin_utc > now_utc:
        return UpstreamOriginCheck(status="future")
    if effective_ttl_seconds <= 0:
        return UpstreamOriginCheck(status="stale", cached_at=origin_utc, expires_at=origin_utc)
    expires_at = origin_utc + timedelta(seconds=effective_ttl_seconds)
    if expires_at <= now_utc:
        return UpstreamOriginCheck(status="stale", cached_at=origin_utc, expires_at=expires_at)
    if caller_max_age_seconds is not None and (
        caller_max_age_seconds <= 0
        or (now_utc - origin_utc) > timedelta(seconds=caller_max_age_seconds)
    ):
        return UpstreamOriginCheck(status="stale", cached_at=origin_utc, expires_at=expires_at)
    return UpstreamOriginCheck(status="valid_fresh", cached_at=origin_utc, expires_at=expires_at)


def is_validated_structured_scrapecreators_response(
    response: SearchResponse | FetchResponse,
) -> bool:
    """Return True only for validated structured ScrapeCreators results (SEC-06 scoping)."""
    if response.provider != SCRAPECREATORS_PROVIDER:
        return False
    meta = response.provider_metadata
    if not isinstance(meta, Mapping):
        return False
    route_id = meta.get("route_id")
    if not isinstance(route_id, str) or (descriptor := ROUTE_BY_ID.get(route_id)) is None:
        return False
    expected_primitive = "search" if isinstance(response, SearchResponse) else "fetch"
    if (
        descriptor.exposure != "enabled"
        or descriptor.primitive != expected_primitive
        or meta.get("platform") != descriptor.platform
        or meta.get("resource") != descriptor.resource
    ):
        return False
    if isinstance(response, FetchResponse):
        doc_meta = response.document.metadata
        return bool(
            isinstance(doc_meta, Mapping)
            and doc_meta.get("platform") == descriptor.platform
            and doc_meta.get("resource") == descriptor.resource
        )
    return True


__all__ = [
    "SCRAPECREATORS_CACHE_MAX_AGE_SECONDS",
    "SCRAPECREATORS_FETCH_VOLATILITY_DEFAULTS",
    "SCRAPECREATORS_PROVIDER",
    "SCRAPECREATORS_SEARCH_MAX_TTL_SECONDS",
    "UpstreamOriginCheck",
    "canonicalize_scrapecreators_fetch_url",
    "classify_scrapecreators_fetch_volatility",
    "is_confirmed_upstream_hit",
    "is_validated_structured_scrapecreators_response",
    "normalize_scrapecreators_profile_options",
    "provider_key_has_scrapecreators",
    "provider_key_includes_scrapecreators",
    "request_uses_scrapecreators",
    "resolve_scrapecreators_fetch_descriptor",
    "resolve_scrapecreators_search_descriptor",
    "scrapecreators_cache_max_age_seconds",
    "scrapecreators_disables_semantic_lookup",
    "scrapecreators_search_recency_tier",
    "select_upstream_cache_max_age",
    "shared_account_provider_key",
    "validate_upstream_origin_timestamp",
]
