"""Pure cache volatility heuristics, TTL clamping, freshness, and Stage 2 lexical guard."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Final
from urllib.parse import urlsplit

from pydantic import AnyHttpUrl

from polyweb.models.cache import (
    CacheVolatilityTier,
    ClassificationResult,
    ClassifierBackendKind,
    EffectiveCachePolicy,
)
from polyweb.models.contracts import SearchRequest, SearchResponse
from polyweb.models.provider_options import FirecrawlSource, SearchProviderOptions
from polyweb.services.scrapecreators_cache import (
    SCRAPECREATORS_SEARCH_MAX_TTL_SECONDS,
    request_uses_scrapecreators,
    scrapecreators_search_recency_tier,
)


def _word_set(spec: str) -> frozenset[str]:
    return frozenset(spec.split())


def _padded_phrases(spec: str) -> tuple[str, ...]:
    return tuple(f" {phrase} " for phrase in spec.split("|"))


_TIER_RANK: Final = {tier: rank for rank, tier in enumerate(CacheVolatilityTier)}
_TIER_SPECS: Final[dict[CacheVolatilityTier, tuple[str, float, str]]] = {
    CacheVolatilityTier.REALTIME: ("live_or_recency_query", 0.92, "Realtime trigger."),
    CacheVolatilityTier.DYNAMIC: ("news_or_release", 0.84, "Dynamic news/release."),
    CacheVolatilityTier.EVERGREEN: ("reference_or_concept", 0.85, "Evergreen pattern."),
    CacheVolatilityTier.SEMI_STATIC: ("general_web", 0.72, "General web query."),
}
_NEWS_DOMAINS: Final = _word_set(
    "reuters.com apnews.com bloomberg.com cnbc.com bbc.com cnn.com "
    "theverge.com techcrunch.com wsj.com ft.com"
)
_REALTIME_HOSTS: Final = _word_set("weather.com accuweather.com forecast.weather.gov")
_EVERGREEN_HOSTS: Final = _word_set(
    "wikipedia.org rfc-editor.org datatracker.ietf.org arxiv.org doi.org developer.mozilla.org"
)
_REALTIME_PATH_SEGMENTS: Final = _word_set(
    "live liveblog live-updates realtime weather forecast quote ticker score scores"
)
_DYNAMIC_PATH_SEGMENTS: Final = _word_set(
    "news breaking changelog release releases status pricing feed latest"
)
_EVERGREEN_PATH_SEGMENTS: Final = _word_set("wiki rfc spec specification")
_NEGATION_TOKENS: Final = _word_set(
    "not without no disable disabled exclude except never non avoid cannot don't doesn't didn't "
    "can't won't isn't aren't wasn't weren't shouldn't wouldn't couldn't haven't hasn't hadn't"
)
_SINGLE_CHAR_ENTITIES: Final = frozenset("bcdefghjklmnopqrstuvwxyz")
_POSIX_ERRNOS: Final = _word_set(
    "econnrefused econnreset econnaborted etimedout eaddrinuse eaddrnotavail epipe ehostunreach "
    "ehostdown enetunreach enetdown enetreset eagain ewouldblock eacces eperm ebadf enoent eexist "
    "einval eisconn enotconn enomem enospc emfile enfile eproto eprotonosupport efault eintr ebusy "
    "erofs eloop enametoolong enotdir eisdir enotempty esrch echild edeadlk enosys eio enxio e2big "
    "enoexec enotsock edestaddrreq emsgsize eopnotsupp eafnosupport ealready einprogress"
)
_RANGE_TIERS: Final = {
    **dict.fromkeys(("h", "ph", "hour", "d", "pd", "day"), CacheVolatilityTier.REALTIME),
    **dict.fromkeys(("w", "pw", "week"), CacheVolatilityTier.DYNAMIC),
    **dict.fromkeys(("m", "pm", "month", "y", "py", "year"), CacheVolatilityTier.SEMI_STATIC),
}
_QDR_UNIT_TIERS: Final = {
    **dict.fromkeys(("s", "n", "h", "d"), CacheVolatilityTier.REALTIME),
    "w": CacheVolatilityTier.DYNAMIC,
    **dict.fromkeys(("m", "y"), CacheVolatilityTier.SEMI_STATIC),
}
_SERPER_QDR_UNIT_TIERS: Final = {
    **dict.fromkeys(("s", "n", "h", "d"), CacheVolatilityTier.REALTIME),
    **dict.fromkeys(("w", "m"), CacheVolatilityTier.DYNAMIC),
    "y": CacheVolatilityTier.SEMI_STATIC,
}
_SERPER_SEARCH_TYPE_TIERS: Final[dict[str, CacheVolatilityTier]] = {
    "news": CacheVolatilityTier.REALTIME,
    "shopping": CacheVolatilityTier.DYNAMIC,
    "places": CacheVolatilityTier.SEMI_STATIC,
    "maps": CacheVolatilityTier.SEMI_STATIC,
    "scholar": CacheVolatilityTier.EVERGREEN,
    "patents": CacheVolatilityTier.EVERGREEN,
}
_REALTIME_PHRASES: Final = _padded_phrases(
    "today|tonight|right now|breaking news|latest news|live score|stock price|share price|"
    "crypto price|bitcoin price|eth price|weather|forecast|temperature|current price|"
    "current time|exchange rate|live update|live updates|happening now|air quality index|"
    "market cap today"
)
_DYNAMIC_PHRASES: Final = _padded_phrases(
    "latest|recent|new release|changelog|release notes|pricing|outage|status page|"
    "benchmark|comparison|current version"
)
_EVERGREEN_PHRASES: Final = _padded_phrases(
    "what is|how does|how to implement|definition of|algorithm|theorem|formula|history of|"
    "difference between|big o|syntax|specification|design pattern|data structure"
)

# Linear-time O(N) tables and patterns run on NFKC-normalized lowercased text.
_QUOTE_TABLE: Final = str.maketrans("\u2018\u2019\u201c\u201d", "''\"\"")
_NON_ALNUM_TABLE: Final = str.maketrans(
    {chr(code): " " for code in range(128) if not chr(code).isalnum()}
)
_WORD_DELIM_TABLE: Final = _NON_ALNUM_TABLE | {ord("'"): "'"}
_QDR_RE: Final = re.compile(r"^qdr:([snhdwmy])(\d*)$")
_BEST_YEAR_RE: Final = re.compile(r" best(?: [a-z0-9]{1,24}){1,4} 202\d ")
_RFC_RE: Final = re.compile(r"\brfc ?\d{1,6}\b")
_ERROR_CODE_RE: Final = re.compile(r"\b(?:0x[0-9a-f]{1,16}|http ?[45]\d{2}|[45]\d{2} error)\b")
_ERR_PREFIX_RE: Final = re.compile(r"\berr_[a-z0-9_]{1,40}\b")
_QUOTED_RE: Final = re.compile(r'"[^"]+"')
_OPERATOR_RE: Final = re.compile(r"(?<![a-z0-9_-])-?(?:site|filetype|inurl|intitle|ext|define):\S+")
_TOKEN_RE: Final = re.compile(r"[a-z0-9]+(?:[._-][a-z0-9]+)*%?")
_DIGIT_RE: Final = re.compile(r"\d")


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _normalize_text(query: str) -> str:
    normalized = unicodedata.normalize("NFKC", query).translate(_QUOTE_TABLE)
    return " ".join(normalized.split()).lower()


def _domain_matches(host: str, roots: frozenset[str]) -> bool:
    cleaned = host.strip().rstrip(".").lower().removeprefix("www.")
    return bool(cleaned) and (
        cleaned in roots or any(cleaned.endswith(f".{root}") for root in roots)
    )


def _split_url(raw_url: str) -> tuple[str, str]:
    try:
        parsed = urlsplit(raw_url.strip())
    except ValueError:
        return "", ""
    return (parsed.hostname or "").rstrip(".").lower().removeprefix("www."), parsed.path.lower()


def _parse_time_range(raw: str | None) -> CacheVolatilityTier | None:
    token = raw.strip().lower() if raw else ""
    if (match := _QDR_RE.match(token)) is not None:
        return _QDR_UNIT_TIERS[match.group(1)]
    return _RANGE_TIERS.get(token)


def _has_live_provider_filter(options: SearchProviderOptions) -> bool:
    # Intentionally maps brave.result_filter ("news") and you.livecrawl ("news") to REALTIME.
    brave_filters = options.brave.result_filter if options.brave is not None else None
    if brave_filters and "news" in brave_filters:
        return True
    live_flags = (
        options.exa.category == "news" if options.exa is not None else False,
        options.keenable.mode == "realtime" if options.keenable is not None else False,
        options.serper.search_type == "news" if options.serper is not None else False,
        options.tinyfish.domain_type == "news" if options.tinyfish is not None else False,
        options.tavily.topic == "news" if options.tavily is not None else False,
        options.you.livecrawl == "news" if options.you is not None else False,
    )
    return any(live_flags)


def _serper_recency_tiers(options: SearchProviderOptions) -> list[CacheVolatilityTier]:
    if options.serper is None:
        return []
    tiers: list[CacheVolatilityTier] = []
    if (vertical_tier := _SERPER_SEARCH_TYPE_TIERS.get(options.serper.search_type)) is not None:
        tiers.append(vertical_tier)
    if options.serper.tbs:
        token = options.serper.tbs.strip().lower()
        if (match := _QDR_RE.match(token)) is not None:
            tiers.append(_SERPER_QDR_UNIT_TIERS[match.group(1)])
        elif (fallback := _RANGE_TIERS.get(token)) is not None:
            tiers.append(fallback)
    return tiers


def _firecrawl_recency_tiers(options: SearchProviderOptions) -> list[CacheVolatilityTier]:
    if options.firecrawl is None:
        return []
    sources = options.firecrawl.sources or ()
    if any((source if isinstance(source, str) else source.type) == "news" for source in sources):
        return [CacheVolatilityTier.REALTIME]
    raw_ranges = [
        options.firecrawl.tbs,
        *(source.tbs for source in sources if isinstance(source, FirecrawlSource)),
    ]
    return [tier for value in raw_ranges if (tier := _parse_time_range(value)) is not None]


def _numeric_recency_tier(options: SearchProviderOptions) -> CacheVolatilityTier | None:
    tinyfish_minutes = options.tinyfish.recency_minutes if options.tinyfish is not None else None
    tavily_minutes = (
        options.tavily.days * 1440
        if options.tavily is not None and options.tavily.days is not None
        else None
    )
    minute_windows = [
        minutes for minutes in (tinyfish_minutes, tavily_minutes) if minutes is not None
    ]
    if not minute_windows:
        return None
    tightest_minutes = min(minute_windows)
    if tightest_minutes <= 1440:
        return CacheVolatilityTier.REALTIME
    if tightest_minutes <= 10_080:
        return CacheVolatilityTier.DYNAMIC
    return CacheVolatilityTier.SEMI_STATIC


def _provider_recency_tier(options: SearchProviderOptions | None) -> CacheVolatilityTier | None:
    # Intentionally bounds tavily.topic=="finance" to DYNAMIC without forcing realtime bypass.
    if options is None:
        return None
    if _has_live_provider_filter(options):
        return CacheVolatilityTier.REALTIME
    tiers = [*_firecrawl_recency_tiers(options), *_serper_recency_tiers(options)]
    raw_ranges = (
        options.brave.freshness if options.brave is not None else None,
        options.tavily.time_range if options.tavily is not None else None,
        options.you.freshness if options.you is not None else None,
    )
    tiers.extend(tier for value in raw_ranges if (tier := _parse_time_range(value)) is not None)
    if (numeric_tier := _numeric_recency_tier(options)) is not None:
        tiers.append(numeric_tier)
    if (sc_tier := scrapecreators_search_recency_tier(options.scrapecreators)) is not None:
        if sc_tier is CacheVolatilityTier.REALTIME:
            return CacheVolatilityTier.REALTIME
        tiers.append(sc_tier)
    if options.tavily is not None and options.tavily.topic == "finance":
        tiers.append(CacheVolatilityTier.DYNAMIC)
    return min(tiers, key=_TIER_RANK.__getitem__, default=None)


def has_tight_recency_filter(request: SearchRequest) -> bool:
    """Return whether ``request`` carries a provider filter requiring realtime bypass."""
    return _provider_recency_tier(request.provider_options) is CacheVolatilityTier.REALTIME


def ttl_for_volatility(
    category: CacheVolatilityTier,
    policy: EffectiveCachePolicy,
    *,
    base_ttl_seconds: int | None = None,
) -> int:
    """Resolve monotonic non-negative TTL for ``category`` (REALTIME is always 0)."""
    tier = CacheVolatilityTier(category)
    base_ttl = max(0, policy.cache_ttl_seconds if base_ttl_seconds is None else base_ttl_seconds)
    if not policy.cache_enabled or tier is CacheVolatilityTier.REALTIME or base_ttl == 0:
        return 0
    if tier is CacheVolatilityTier.DYNAMIC:
        return min(base_ttl, max(0, policy.cache_ttl_dynamic_seconds))
    if tier is CacheVolatilityTier.EVERGREEN:
        return max(base_ttl, max(0, policy.cache_ttl_evergreen_seconds))
    return base_ttl


def resolve_search_tier(
    category: CacheVolatilityTier,
    *,
    time_range: str | None = None,
    request: SearchRequest | None = None,
) -> CacheVolatilityTier:
    """Resolve effective search tier with vertical promotion and time-range tightening."""
    request_tier = _provider_recency_tier(request.provider_options) if request is not None else None
    base_category = CacheVolatilityTier(category)
    if (
        base_category is CacheVolatilityTier.SEMI_STATIC
        and request_tier is CacheVolatilityTier.EVERGREEN
    ):
        base_category = CacheVolatilityTier.EVERGREEN
    candidates = (base_category, _parse_time_range(time_range), request_tier)
    return min((tier for tier in candidates if tier is not None), key=_TIER_RANK.__getitem__)


def resolve_search_ttl(
    category: CacheVolatilityTier,
    *,
    policy: EffectiveCachePolicy,
    time_range: str | None = None,
    request: SearchRequest | None = None,
    caller_max_age_seconds: int | None = None,
) -> int:
    """Resolve search TTL with REALTIME=0, time_range tightening, and optional max-age clamp."""
    effective_tier = resolve_search_tier(category, time_range=time_range, request=request)
    ttl = ttl_for_volatility(effective_tier, policy)
    if request is not None and request_uses_scrapecreators(request):
        ttl = min(ttl, SCRAPECREATORS_SEARCH_MAX_TTL_SECONDS)
    return ttl if caller_max_age_seconds is None else min(ttl, max(0, caller_max_age_seconds))


def resolve_fetch_ttl(
    category: CacheVolatilityTier = CacheVolatilityTier.SEMI_STATIC,
    *,
    policy: EffectiveCachePolicy,
    caller_max_age_seconds: int | None = None,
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
    created_utc, expires_utc, now_utc = _as_utc(created_at), _as_utc(expires_at), _as_utc(now)
    if not (created_utc < expires_utc and now_utc < expires_utc):
        return False
    if caller_max_age_seconds is None:
        return True
    return caller_max_age_seconds > 0 and (now_utc - created_utc) <= timedelta(
        seconds=caller_max_age_seconds
    )


def _build_classification(
    tier: CacheVolatilityTier,
    policy: EffectiveCachePolicy,
    sub_category: str | None = None,
    base_ttl_seconds: int | None = None,
) -> ClassificationResult:
    default_sub_category, confidence, reason = _TIER_SPECS[tier]
    ttl = ttl_for_volatility(tier, policy, base_ttl_seconds=base_ttl_seconds)
    return ClassificationResult(
        category=tier,
        sub_category=sub_category or default_sub_category,
        recommended_ttl_seconds=ttl,
        confidence=confidence,
        source=ClassifierBackendKind.HEURISTIC,
        reason=reason,
        cacheable=ttl > 0,
    )


def _signal_tier(
    published_dates: Sequence[datetime],
    result_domains: Sequence[str],
    now: datetime | None,
) -> CacheVolatilityTier | None:
    if not published_dates and not result_domains:
        return None
    reference_time = _as_utc(now) if now is not None else datetime.now(UTC)
    utc_dates = [_as_utc(timestamp) for timestamp in published_dates]
    breaking_count = sum(
        timestamp >= reference_time - timedelta(hours=2) for timestamp in utc_dates
    )
    recent_count = sum(timestamp >= reference_time - timedelta(days=3) for timestamp in utc_dates)
    news_count = sum(_domain_matches(domain, _NEWS_DOMAINS) for domain in result_domains)
    if breaking_count >= 2 or (breaking_count >= 1 and news_count >= 2):
        return CacheVolatilityTier.REALTIME
    return CacheVolatilityTier.DYNAMIC if recent_count >= 2 or news_count >= 2 else None


def classify_query_heuristic(
    query: str,
    *,
    policy: EffectiveCachePolicy,
    tight_recency: bool = False,
    published_dates: Sequence[datetime] = (),
    result_domains: Sequence[str] = (),
    now: datetime | None = None,
) -> ClassificationResult:
    """Canonical sub-millisecond deterministic query volatility classifier (REALTIME = TTL 0)."""
    normalized = _normalize_text(query)
    padded = f" {' '.join(normalized.translate(_NON_ALNUM_TABLE).split())} "
    signal = _signal_tier(published_dates, result_domains, now)
    if tight_recency or any(phrase in padded for phrase in _REALTIME_PHRASES):
        return _build_classification(CacheVolatilityTier.REALTIME, policy)
    if signal is CacheVolatilityTier.REALTIME:
        return _build_classification(CacheVolatilityTier.REALTIME, policy, "breaking_results")
    is_dynamic = signal is CacheVolatilityTier.DYNAMIC or bool(_BEST_YEAR_RE.search(padded))
    if is_dynamic or any(phrase in padded for phrase in _DYNAMIC_PHRASES):
        return _build_classification(CacheVolatilityTier.DYNAMIC, policy)
    if any(phrase in padded for phrase in _EVERGREEN_PHRASES) or _RFC_RE.search(normalized):
        return _build_classification(CacheVolatilityTier.EVERGREEN, policy)
    return _build_classification(CacheVolatilityTier.SEMI_STATIC, policy)


def refine_volatility_from_results(
    initial: ClassificationResult,
    response: SearchResponse,
    *,
    policy: EffectiveCachePolicy,
    now: datetime | None = None,
) -> ClassificationResult:
    """Monotonically tighten volatility from fetched results before miss logging (REG-07)."""
    if initial.category is CacheVolatilityTier.REALTIME:
        return initial.model_copy(update={"recommended_ttl_seconds": 0, "cacheable": False})
    published_dates = [
        item.published_at for item in response.results if item.published_at is not None
    ]
    result_domains = [_split_url(str(item.url))[0] for item in response.results]
    signal = _signal_tier(published_dates, result_domains, now)
    upgraded_tier = (
        signal if signal is not None and _TIER_RANK[signal] < _TIER_RANK[initial.category] else None
    )
    target_tier = upgraded_tier or initial.category
    tier_ceiling = ttl_for_volatility(target_tier, policy)
    clamped_ttl = min(initial.recommended_ttl_seconds, tier_ceiling) if initial.cacheable else 0
    if upgraded_tier is None:
        return initial.model_copy(
            update={"recommended_ttl_seconds": clamped_ttl, "cacheable": clamped_ttl > 0}
        )
    sub_category = (
        "breaking_results"
        if target_tier is CacheVolatilityTier.REALTIME
        else "news_or_recent_results"
    )
    refined = _build_classification(target_tier, policy, sub_category)
    return refined.model_copy(
        update={
            "recommended_ttl_seconds": clamped_ttl,
            "confidence": max(initial.confidence, refined.confidence),
            "source": initial.source,
            "cacheable": clamped_ttl > 0,
        }
    )


def classify_fetch_url_volatility(
    url: str | AnyHttpUrl, *, policy: EffectiveCachePolicy
) -> ClassificationResult:
    """Classify fetch URL volatility deterministically with ``REALTIME -> TTL 0``."""
    host, path = _split_url(str(url))
    path_segments = set(path.strip("/").split("/"))
    if _domain_matches(host, _REALTIME_HOSTS) or path_segments & _REALTIME_PATH_SEGMENTS:
        tier = CacheVolatilityTier.REALTIME
    elif (
        _domain_matches(host, _NEWS_DOMAINS)
        or host.startswith(("status.", "news."))
        or path_segments & _DYNAMIC_PATH_SEGMENTS
    ):
        tier = CacheVolatilityTier.DYNAMIC
    elif (
        _domain_matches(host, _EVERGREEN_HOSTS)
        or path_segments & _EVERGREEN_PATH_SEGMENTS
        or _RFC_RE.search(path)
    ):
        tier = CacheVolatilityTier.EVERGREEN
    else:
        tier = CacheVolatilityTier.SEMI_STATIC
    return _build_classification(tier, policy, base_ttl_seconds=policy.fetch_cache_ttl_seconds)


def _extract_error_codes(
    text: str, raw_error_codes: tuple[str, ...], words: frozenset[str]
) -> frozenset[str]:
    prefixed_codes = (match.group(0) for match in _ERR_PREFIX_RE.finditer(text))
    return frozenset(
        token.replace(" ", "")
        for token in (*raw_error_codes, *prefixed_codes, *(words & _POSIX_ERRNOS))
    )


def _extract_digit_tokens(stripped_text: str) -> frozenset[str]:
    if not _DIGIT_RE.search(stripped_text):
        return frozenset()
    return frozenset(
        token
        for match in _TOKEN_RE.finditer(stripped_text)
        if _DIGIT_RE.search(token := match.group(0))
    )


def _lexical_signature(query: str) -> tuple[frozenset[str], ...]:
    text = _normalize_text(query)
    raw_error_codes = tuple(match.group(0) for match in _ERROR_CODE_RE.finditer(text))
    stripped = _ERROR_CODE_RE.sub(" ", text) if raw_error_codes else text
    raw_words = stripped.translate(_WORD_DELIM_TABLE).split()
    words = frozenset(token.strip("'") for token in set(raw_words))
    quoted = frozenset(match.group(0)[1:-1].strip() for match in _QUOTED_RE.finditer(text))
    operators = (
        frozenset(match.group(0) for match in _OPERATOR_RE.finditer(text))
        if ":" in text
        else frozenset[str]()
    )
    return (
        _extract_digit_tokens(stripped),
        _extract_error_codes(text, raw_error_codes, words),
        quoted,
        operators,
        words & _SINGLE_CHAR_ENTITIES,
        words & _NEGATION_TOKENS,
    )


def passes_lexical_entity_guard(incoming_query: str, cached_query: str) -> bool:
    """Stage 2 deterministic lexical/entity guard (< 0.5 ms, linear-time O(N)).

    Guards NFKC-normalized digit-bearing alphanumeric tokens, HTTP/hex/ERR_/POSIX
    error codes, quoted phrases, search operators (including negated ``-site:``),
    single-character entity tokens (excluding ``a`` and ``i``), and negations.
    Proper-noun, ticker, and non-Latin entity swaps (e.g., ``AAPL``/``MSFT``,
    ``nginx``/``caddy``, ``東京``/``大阪``, ``paris``/``lyon``) rely on Stage 3
    verification in ``cache_semantic.py`` so valid paraphrases remain eligible.
    """
    return _lexical_signature(incoming_query) == _lexical_signature(cached_query)


__all__ = [
    "classify_fetch_url_volatility",
    "classify_query_heuristic",
    "has_tight_recency_filter",
    "is_entry_fresh",
    "passes_lexical_entity_guard",
    "refine_volatility_from_results",
    "resolve_fetch_ttl",
    "resolve_search_tier",
    "resolve_search_ttl",
    "ttl_for_volatility",
]
