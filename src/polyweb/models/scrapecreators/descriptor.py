"""Pure typed route descriptor contracts for the pinned ScrapeCreators OpenAPI snapshot.

This module lives strictly inside ``polyweb.models`` and imports only the
standard library. Adapters, services, and option validators share these
immutable descriptors to derive HTTP operations, option compatibility, cursor
codecs, charge ceilings, freshness tiers, and deadline profiles without
duplicating route metadata.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, Literal

SCRAPECREATORS_OPENAPI_SHA256: Final[str] = (
    "15a3d0c99b0573b8dcf04fa7c2b149f7fdf1a6fb5491902643192d3302469e53"
)
SCRAPECREATORS_OPENAPI_DATE: Final[str] = "2026-12-20"
SCRAPECREATORS_OPENAPI_PATH_COUNT: Final[int] = 211
SCRAPECREATORS_OPENAPI_OPERATION_COUNT: Final[int] = 214
SCRAPECREATORS_OPENAPI_GROUP_COUNT: Final[int] = 34
SCRAPECREATORS_OPENAPI_TAG_COUNT: Final[int] = 39
SCRAPECREATORS_CACHE_MAX_AGE_VALUES: Final[tuple[str, ...]] = ("1d", "3d", "7d", "14d", "30d")
SCRAPECREATORS_POST_FALLBACK_THRESHOLD_BYTES: Final[int] = 8_192
TIKTOK_AD_LIBRARY_MAX_SAFE_INT: Final[int] = 9_007_199_254_740_991

# Public TikTok Ads Library covers EU/EEA + UK codes (plus "all").
TIKTOK_AD_LIBRARY_EU_REGIONS: Final[frozenset[str]] = frozenset(
    {
        "AT",
        "BE",
        "BG",
        "CY",
        "CZ",
        "DE",
        "DK",
        "EE",
        "ES",
        "FI",
        "FR",
        "GB",
        "GR",
        "HR",
        "HU",
        "IE",
        "IS",
        "IT",
        "LI",
        "LT",
        "LU",
        "LV",
        "MT",
        "NL",
        "NO",
        "PL",
        "PT",
        "RO",
        "SE",
        "SI",
        "SK",
        "UK",
    }
)
TIKTOK_AD_LIBRARY_AGES: Final[frozenset[str]] = frozenset(
    {"13-17", "18-24", "25-34", "35-44", "45-54", "55+"}
)
TIKTOK_AD_LIBRARY_REACH: Final[frozenset[str]] = frozenset({"0-10K", "10K-100K", "100K+"})
APPLE_MUSIC_SEARCH_TYPES: Final[tuple[str, ...]] = (
    "all",
    "song",
    "album",
    "artist",
    "playlist",
    "station",
    "music_video",
    "radio_episode",
)

TIKTOK_SHOP_REGIONS: Final[tuple[str, ...]] = (
    "US",
    "GB",
    "DE",
    "FR",
    "IT",
    "ID",
    "MY",
    "MX",
    "PH",
    "SG",
    "ES",
    "TH",
    "VN",
    "BR",
    "JP",
    "IE",
)

GOOGLE_DATE_POSTED_VALUES: Final[tuple[str, ...]] = (
    "last-hour",
    "last-day",
    "last-week",
    "last-month",
    "last-year",
)

ScrapeCreatorsPrimitive = Literal["fetch", "search", "internal", "deferred"]
ScrapeCreatorsHttpMethod = Literal["GET", "POST"]
ScrapeCreatorsExposure = Literal["enabled", "internal", "deferred"]
ScrapeCreatorsVolatility = Literal[
    "realtime",
    "search",
    "feed",
    "comments",
    "profile",
    "post",
    "link_in_bio",
    "transcript",
    "none",
]
ScrapeCreatorsDeadlineProfile = Literal["standard", "transcript", "internal", "deferred"]
ScrapeCreatorsAiMode = Literal[
    "none",
    "native_only",
    "short_free_long_paid",
    "ai_only_long_paid",
    "fallback_ai_long_paid",
]
ScrapeCreatorsCacheMaxAge = Literal["1d", "3d", "7d", "14d", "30d"]


@dataclass(frozen=True)
class CursorSpec:
    """Pagination parameter codec for one ScrapeCreators route."""

    wire_param: str
    wire_type: Literal["string", "integer"] = "string"
    required: bool = False
    min_value: int | None = None
    max_value: int | None = None
    accepts_page_option: bool = False
    post_overflow: bool = False
    alias_wire_params: tuple[str, ...] = ()


@dataclass(frozen=True)
class OptionMultiplier:
    """Option-driven maximum credit charge override."""

    option: str
    credits: int


@dataclass(frozen=True)
class PricingSpec:
    """Credit pricing and paid-AI boundary for one route."""

    base_credits: int = 1
    multipliers: tuple[OptionMultiplier, ...] = ()
    ai_mode: ScrapeCreatorsAiMode = "none"
    empty_free: bool = False
    notes: str = ""


@dataclass(frozen=True)
class FreshnessSpec:
    """Cache volatility tier and upstream shared-cache eligibility."""

    volatility: ScrapeCreatorsVolatility
    supports_cache_max_age: bool = False


@dataclass(frozen=True)
class DeadlineSpec:
    """Provider timeout and outer admission budget profile."""

    profile: ScrapeCreatorsDeadlineProfile
    provider_timeout_seconds: int
    outer_budget_seconds: int


STANDARD_DEADLINE: Final[DeadlineSpec] = DeadlineSpec("standard", 35, 45)
TRANSCRIPT_DEADLINE: Final[DeadlineSpec] = DeadlineSpec("transcript", 90, 100)
INTERNAL_DEADLINE: Final[DeadlineSpec] = DeadlineSpec("internal", 15, 20)
DEFERRED_DEADLINE: Final[DeadlineSpec] = DeadlineSpec("deferred", 0, 0)


@dataclass(frozen=True)
class HostPathMatcher:
    """Public host allowlist and URL path contract for one route."""

    hosts: tuple[str, ...] = ()
    path_pattern: str = ""
    url_wire_param: str | None = None
    default_for_url: bool = False


@dataclass(frozen=True)
class ScrapeCreatorsRouteDescriptor:
    """Complete immutable specification of one pinned ScrapeCreators operation."""

    route_id: str
    primitive: ScrapeCreatorsPrimitive
    exposure: ScrapeCreatorsExposure
    family: str
    platform: str
    resource: str
    method: ScrapeCreatorsHttpMethod
    path: str
    matcher: HostPathMatcher
    wire_params: tuple[tuple[str, str], ...] = ()
    enum_constraints: tuple[tuple[str, tuple[str, ...]], ...] = ()
    documented_value_constraints: tuple[tuple[str, tuple[str, ...]], ...] = ()
    required_options: tuple[str, ...] = ()
    any_of_options: tuple[tuple[str, ...], ...] = ()
    companion_options: tuple[tuple[str, str], ...] = ()
    paired_options: tuple[tuple[str, str], ...] = ()
    mutually_exclusive_options: tuple[tuple[str, str], ...] = ()
    conditional_required_options: tuple[tuple[str, str, str], ...] = ()
    cursor: CursorSpec | None = None
    normalizer: str = ""
    pricing: PricingSpec = PricingSpec()
    freshness: FreshnessSpec = FreshnessSpec("none", False)
    deadline: DeadlineSpec = STANDARD_DEADLINE
    query_wire_param: str | None = None
    default_search_resource: bool = False
    is_post_fallback: bool = False
    post_fallback_path: str | None = None
    status_reason: str | None = None
    extra_wire_params: tuple[str, ...] = ()

    @property
    def allowed_options(self) -> frozenset[str]:
        """Option keys accepted in ``providerOptions.scrapecreators`` for this route."""
        names = {option for option, _ in self.wire_params}
        if self.cursor is not None:
            names.add("cursor")
            if self.cursor.accepts_page_option:
                names.add("page")
        if self.freshness.supports_cache_max_age and self.primitive == "fetch":
            names.add("cache_max_age")
        return frozenset(names)

    @property
    def all_openapi_wire_params(self) -> frozenset[str]:
        """All vendor wire parameter names declared in OpenAPI for this operation."""
        names = {wire for _, wire in self.wire_params}
        names.update(self.extra_wire_params)
        if self.matcher.url_wire_param:
            names.add(self.matcher.url_wire_param)
        if self.query_wire_param:
            names.add(self.query_wire_param)
        if self.cursor is not None:
            names.add(self.cursor.wire_param)
            names.update(self.cursor.alias_wire_params)
        if self.freshness.supports_cache_max_age:
            names.add("cache_max_age")
        return frozenset(names)

    @property
    def allowed_openapi_required_params(self) -> frozenset[str]:
        """Wire parameters permitted to be marked ``required: true`` in OpenAPI."""
        names = {wire for opt in self.required_options if (wire := self.wire_param_for(opt))}
        if self.matcher.url_wire_param:
            names.add(self.matcher.url_wire_param)
        if self.query_wire_param:
            names.add(self.query_wire_param)
        if self.cursor is not None and self.cursor.required:
            names.add(self.cursor.wire_param)
        if self.exposure != "enabled":
            names.update(self.extra_wire_params)
        return frozenset(names)

    def wire_param_for(self, option: str) -> str | None:
        """Return the vendor wire parameter name for one caller option."""
        for opt_name, wire_name in self.wire_params:
            if opt_name == option:
                return wire_name
        if option == "cache_max_age" and self.freshness.supports_cache_max_age:
            return "cache_max_age"
        if option in {"cursor", "page"} and self.cursor is not None:
            return self.cursor.wire_param
        return None

    def allowed_values(self, option: str) -> tuple[str, ...] | None:
        """Return allowed enum or documented strings for one option on this route."""
        for opt_name, values in (*self.enum_constraints, *self.documented_value_constraints):
            if opt_name == option:
                return values
        if option == "cache_max_age" and self.freshness.supports_cache_max_age:
            return SCRAPECREATORS_CACHE_MAX_AGE_VALUES
        return None


def _split_csv(raw: str) -> tuple[str, ...]:
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def _parse_opts(raw: str) -> tuple[tuple[str, str], ...]:
    parsed: list[tuple[str, str]] = []
    for item in _split_csv(raw):
        if "->" in item:
            opt, wire = item.split("->", 1)
            parsed.append((opt.strip(), wire.strip()))
        else:
            parsed.append((item, item))
    return tuple(parsed)


def _parse_pairs(raw: str, sep: str) -> tuple[tuple[str, str], ...]:
    pairs: list[tuple[str, str]] = []
    for item in _split_csv(raw):
        left, right = item.split(sep, 1)
        pairs.append((left.strip(), right.strip()))
    return tuple(pairs)


@dataclass(frozen=True)
class FamilyBuilder:
    """Concise family-scoped constructor for ScrapeCreators route descriptors."""

    family: str
    platform: str
    hosts: tuple[str, ...] = ()

    def fetch(
        self,
        resource: str,
        path: str,
        path_pattern: str = "",
        *,
        route_id: str | None = None,
        hosts: tuple[str, ...] | None = None,
        wire: str | None = "url",
        default: bool = False,
        opts: str = "",
        enums: tuple[tuple[str, tuple[str, ...]], ...] = (),
        doc_values: tuple[tuple[str, tuple[str, ...]], ...] = (),
        req: str = "",
        companions: str = "",
        cursor: CursorSpec | None = None,
        pricing: PricingSpec | None = None,
        vol: ScrapeCreatorsVolatility = "post",
        cache: bool = False,
        deadline: DeadlineSpec = STANDARD_DEADLINE,
        post_fallback: bool = False,
        reason: str | None = None,
    ) -> ScrapeCreatorsRouteDescriptor:
        rid = route_id or f"{self.platform}.{resource}"
        route_hosts = self.hosts if hosts is None else hosts
        return ScrapeCreatorsRouteDescriptor(
            route_id=rid,
            primitive="fetch",
            exposure="enabled",
            family=self.family,
            platform=self.platform,
            resource=resource,
            method="GET",
            path=path,
            matcher=HostPathMatcher(route_hosts, path_pattern, wire, default),
            wire_params=_parse_opts(opts),
            enum_constraints=enums,
            documented_value_constraints=doc_values,
            required_options=_split_csv(req),
            companion_options=_parse_pairs(companions, ":"),
            cursor=cursor,
            normalizer=rid,
            pricing=pricing if pricing is not None else PricingSpec(),
            freshness=FreshnessSpec(vol, cache),
            deadline=deadline,
            post_fallback_path=path if post_fallback else None,
            status_reason=reason,
        )

    def search(
        self,
        resource: str,
        path: str,
        *,
        route_id: str | None = None,
        query: str | None = "query",
        default: bool = False,
        opts: str = "",
        enums: tuple[tuple[str, tuple[str, ...]], ...] = (),
        doc_values: tuple[tuple[str, tuple[str, ...]], ...] = (),
        req: str = "",
        any_of: tuple[tuple[str, ...], ...] = (),
        companions: str = "",
        paired: str = "",
        exclusive: str = "",
        when_eq_req: tuple[tuple[str, str, str], ...] = (),
        cursor: CursorSpec | None = None,
        pricing: PricingSpec | None = None,
        post_fallback: bool = False,
    ) -> ScrapeCreatorsRouteDescriptor:
        rid = route_id or f"{self.platform}.search.{resource}"
        return ScrapeCreatorsRouteDescriptor(
            route_id=rid,
            primitive="search",
            exposure="enabled",
            family=self.family,
            platform=self.platform,
            resource=resource,
            method="GET",
            path=path,
            matcher=HostPathMatcher(),
            wire_params=_parse_opts(opts),
            enum_constraints=enums,
            documented_value_constraints=doc_values,
            required_options=_split_csv(req),
            any_of_options=any_of,
            companion_options=_parse_pairs(companions, ":"),
            paired_options=_parse_pairs(paired, "+"),
            mutually_exclusive_options=_parse_pairs(exclusive, "!"),
            conditional_required_options=when_eq_req,
            cursor=cursor,
            normalizer=rid,
            pricing=pricing if pricing is not None else PricingSpec(),
            freshness=FreshnessSpec("search", False),
            deadline=STANDARD_DEADLINE,
            query_wire_param=query,
            default_search_resource=default,
            post_fallback_path=path if post_fallback else None,
        )


def post_fallback_route(get_route: ScrapeCreatorsRouteDescriptor) -> ScrapeCreatorsRouteDescriptor:
    """Derive the paired JSON POST fallback descriptor from its GET counterpart."""
    return ScrapeCreatorsRouteDescriptor(
        route_id=f"{get_route.route_id}.post",
        primitive=get_route.primitive,
        exposure=get_route.exposure,
        family=get_route.family,
        platform=get_route.platform,
        resource=get_route.resource,
        method="POST",
        path=get_route.path,
        matcher=get_route.matcher,
        wire_params=get_route.wire_params,
        enum_constraints=get_route.enum_constraints,
        documented_value_constraints=get_route.documented_value_constraints,
        required_options=get_route.required_options,
        any_of_options=get_route.any_of_options,
        companion_options=get_route.companion_options,
        paired_options=get_route.paired_options,
        mutually_exclusive_options=get_route.mutually_exclusive_options,
        conditional_required_options=get_route.conditional_required_options,
        cursor=get_route.cursor,
        normalizer=get_route.normalizer,
        pricing=get_route.pricing,
        freshness=get_route.freshness,
        deadline=get_route.deadline,
        query_wire_param=get_route.query_wire_param,
        default_search_resource=False,
        is_post_fallback=True,
        post_fallback_path=None,
        status_reason=get_route.status_reason,
        extra_wire_params=get_route.extra_wire_params,
    )


def internal_route(
    resource: str,
    path: str,
    *,
    extra_wire: str = "",
    reason: str,
) -> ScrapeCreatorsRouteDescriptor:
    """Build an internal non-routable account telemetry route descriptor."""
    rid = f"account.{resource}"
    return ScrapeCreatorsRouteDescriptor(
        route_id=rid,
        primitive="internal",
        exposure="internal",
        family="account",
        platform="account",
        resource=resource,
        method="GET",
        path=path,
        matcher=HostPathMatcher(),
        normalizer=rid,
        pricing=PricingSpec(base_credits=0, notes="Free internal account telemetry"),
        freshness=FreshnessSpec("none", False),
        deadline=INTERNAL_DEADLINE,
        status_reason=reason,
        extra_wire_params=_split_csv(extra_wire),
    )


def deferred_route(
    resource: str,
    path: str,
    *,
    extra_wire: str,
    base_credits: int,
    cache: bool,
    reason: str,
) -> ScrapeCreatorsRouteDescriptor:
    """Build a deferred, explicitly disabled OpenAPI route descriptor."""
    rid = f"creator_tools.{resource}"
    return ScrapeCreatorsRouteDescriptor(
        route_id=rid,
        primitive="deferred",
        exposure="deferred",
        family="creator_tools",
        platform="creator_tools",
        resource=resource,
        method="GET",
        path=path,
        matcher=HostPathMatcher(),
        normalizer=rid,
        pricing=PricingSpec(base_credits=base_credits, notes=reason),
        freshness=FreshnessSpec("none", cache),
        deadline=DEFERRED_DEADLINE,
        status_reason=reason,
        extra_wire_params=_split_csv(extra_wire),
    )


def estimate_paid_ai_transcript_credits(duration_seconds: int) -> int:
    """Return exact paid-AI transcript credits: ``10 * ceil(duration_seconds / 60)``."""
    if isinstance(duration_seconds, bool) or not isinstance(duration_seconds, int):
        raise ValueError("duration_seconds must be a positive integer")
    if duration_seconds <= 0:
        raise ValueError("duration_seconds must be positive")
    return 10 * math.ceil(duration_seconds / 60)


def estimate_route_max_credits(
    descriptor: ScrapeCreatorsRouteDescriptor,
    options: Mapping[str, object] | None = None,
) -> int:
    """Compute the confirmed pre-dispatch maximum credit reservation for one route."""
    if descriptor.exposure == "deferred":
        raise ValueError(f"route {descriptor.route_id!r} is deferred and cannot be dispatched")
    opts = options or {}
    if opts.get("allow_long_transcription") is True:
        raise ValueError(
            "allow_long_transcription=true has no enforceable upstream duration cap and is blocked"
        )
    active_multipliers = [
        rule for rule in descriptor.pricing.multipliers if opts.get(rule.option) is True
    ]
    if len(active_multipliers) > 1:
        names = ", ".join(rule.option for rule in active_multipliers)
        raise ValueError(
            f"combined credit multiplier options ({names}) on {descriptor.route_id!r} are unpriced"
        )
    charge = descriptor.pricing.base_credits
    if active_multipliers and active_multipliers[0].credits > charge:
        charge = active_multipliers[0].credits
    return charge


def should_use_post_fallback(
    descriptor: ScrapeCreatorsRouteDescriptor,
    encoded_url_bytes: int,
) -> bool:
    """Return True only when a route allows POST fallback and the URL exceeds 8 KiB."""
    return (
        descriptor.post_fallback_path is not None
        and encoded_url_bytes > SCRAPECREATORS_POST_FALLBACK_THRESHOLD_BYTES
    )
