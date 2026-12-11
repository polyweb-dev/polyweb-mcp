"""Pure caching policy: normalization, canonical keys, compliance bypasses, guards, and slicing.

All functions in this module are pure and deterministic (no DB or network I/O),
so unit tests verify every security bypass, key invariance, volatility clamp,
and lexical equivalence guard directly.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Final
from uuid import UUID

from polyweb.infrastructure.cache_scrubber import (
    detect_sensitive_items,
    detect_sensitive_text,
    detect_sensitive_url,
    detect_soft_block_content,
)
from polyweb.models.cache import (
    CacheHitTier,
    CachePolicyDecision,
    CacheScope,
    CacheVolatilityTier,
    ClassificationResult,
    ClassifierBackendKind,
    EffectiveCachePolicy,
    ItemCacheInfo,
    ResponseCacheInfo,
    compute_age_seconds,
)
from polyweb.models.contracts import (
    FetchRequest,
    FetchResponse,
    SearchRequest,
    SearchResponse,
    SearchResult,
)
from polyweb.services.aggregation import canonicalize_url

_NORMALIZATION_VERSION: Final[str] = "v1"
_REALTIME_MAX_L1_TTL_SECONDS: Final[int] = 120

_WS_RE = re.compile(r"\s+")
_QUOTED_RE = re.compile(r'"([^"]+)"')
_OPERATOR_RE = re.compile(r"\b(?:site|filetype|inurl|intitle|ext|define):[^\s]+", re.IGNORECASE)
_CVE_RE = re.compile(r"\bCVE-\d{4}-\d{4,7}\b", re.IGNORECASE)
_VERSION_RE = re.compile(r"\bv?\d+\.\d+(?:\.\d+)*(?:-[a-z0-9.]+)?\b", re.IGNORECASE)
_YEAR_RE = re.compile(r"\b(?:19|20)\d{2}\b")
_NUMBER_RE = re.compile(r"\b\d+(?:\.\d+)?%?\b")
_ERROR_CODE_RE = re.compile(
    r"\b(?:0x[0-9a-f]+|HTTP\s*[45]\d{2}|[45]\d{2}\s+error)\b",
    re.IGNORECASE,
)
# Match standard POSIX errno names and ERR_* identifiers case-insensitively so
# lowercased queries (e.g. "econnrefused") match uppercase ("ECONNREFUSED")
# without treating normal English words like "example" as error codes.
_POSIX_ERRNO_RE = re.compile(
    r"\b(?:ERR_[A-Z0-9_]+|E(?:"
    r"CONNREFUSED|CONNRESET|CONNABORTED|TIMEDOUT|ADDRINUSE|ADDRNOTAVAIL|"
    r"HOSTUNREACH|HOSTDOWN|NETUNREACH|NETDOWN|NETRESET|PIPE|AGAIN|WOULDBLOCK|"
    r"ACCES|PERM|NOENT|EXIST|INVAL|ISCONN|NOTCONN|NOMEM|NOSPC|MFILE|NFILE|"
    r"PROTO|PROTONOSUPPORT|FAULT|INTR|BUSY|ROFS|LOOP|NAMETOOLONG|NOTDIR|"
    r"ISDIR|NOTEMPTY|SRCH|CHILD|DEADLK|NOSYS|BADF|IO|NXIO|2BIG|NOEXEC|"
    r"NOTSOCK|DESTADDRREQ|MSGSIZE|OPNOTSUPP|AFNOSUPPORT|ALREADY|INPROGRESS"
    r"))\b",
    re.IGNORECASE,
)
_NEGATION_TOKENS: Final[frozenset[str]] = frozenset(
    {"not", "without", "no", "disable", "disabled", "exclude", "except", "never", "non", "avoid"}
)
_REALTIME_RE = re.compile(
    r"\b(?:today|tonight|right\s+now|breaking\s+news|latest\s+news|live\s+score|"
    r"stock\s+price|share\s+price|crypto\s+price|weather|forecast|temperature|"
    r"current\s+price|current\s+time|exchange\s+rate|live\s+updates?|happening\s+now)\b",
    re.IGNORECASE,
)
_DYNAMIC_RE = re.compile(
    r"\b(?:latest|recent|new\s+release|changelog|release\s+notes|pricing|outage|"
    r"status\s+page|benchmark|comparison|best\s+\w+\s+202\d|current\s+version)\b",
    re.IGNORECASE,
)
_EVERGREEN_RE = re.compile(
    r"\b(?:what\s+is|how\s+does|how\s+to\s+implement|definition\s+of|algorithm|"
    r"theorem|formula|rfc\s*\d+|history\s+of|difference\s+between|big[\s-]o|"
    r"syntax|specification|design\s+pattern|data\s+structure)\b",
    re.IGNORECASE,
)
_NEWS_DOMAINS: Final[frozenset[str]] = frozenset(
    {
        "reuters.com",
        "apnews.com",
        "bloomberg.com",
        "cnbc.com",
        "bbc.com",
        "cnn.com",
        "theverge.com",
        "techcrunch.com",
        "wsj.com",
        "ft.com",
    }
)


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


def normalize_query(query: str) -> str:
    """Normalize a search query deterministically while preserving quotes/operators."""

    text = unicodedata.normalize("NFKC", query).strip().lower()
    text = _WS_RE.sub(" ", text)
    if text.endswith("?") and len(text) > 1:
        text = text.rstrip("?").strip()
    return text


def embedding_fingerprint(
    *,
    model_id: str | None,
    dimensions: int,
    normalization_version: str = _NORMALIZATION_VERSION,
) -> str | None:
    """Return an isolated vector-space fingerprint for ``(model, dims, norm)``."""

    if not model_id:
        return None
    raw = f"{model_id.strip()}|{dimensions}|{normalization_version}|cosine"
    return _sha256_hex(raw)[:16]


def resolve_scope_keys(
    *,
    scope: CacheScope,
    account_id: UUID,
    project_id: UUID,
) -> tuple[tuple[str, ...], str]:
    """Return ``(read_scopes_in_priority_order, write_scope)``."""

    proj_scope = f"project:{account_id}:{project_id}"
    acct_scope = f"account:{account_id}"
    if scope is CacheScope.PROJECT:
        return (proj_scope,), proj_scope
    if scope is CacheScope.PROJECT_PRIVATE_WRITE:
        return (proj_scope, acct_scope), proj_scope
    return (acct_scope,), acct_scope


def _prune_empty_dicts(value: Any) -> Any:
    if not isinstance(value, dict):
        return value
    pruned: dict[str, Any] = {}
    for key, item in value.items():
        cleaned = _prune_empty_dicts(item)
        if isinstance(cleaned, dict) and not cleaned:
            continue
        pruned[key] = cleaned
    return pruned


def _strip_bypass_only_search_opts(opts_dump: dict[str, Any]) -> dict[str, Any]:
    cleaned = dict(opts_dump)
    if isinstance(cleaned.get("brave"), dict):
        brave = dict(cleaned["brave"])
        brave.pop("no_cache", None)
        cleaned["brave"] = brave
    if isinstance(cleaned.get("exa"), dict):
        exa = dict(cleaned["exa"])
        if isinstance(exa.get("contents"), dict):
            contents = dict(exa["contents"])
            contents.pop("max_age_hours", None)
            exa["contents"] = contents
        cleaned["exa"] = exa
    if isinstance(cleaned.get("parallel"), dict):
        parallel = dict(cleaned["parallel"])
        if isinstance(parallel.get("advanced_settings"), dict):
            adv = dict(parallel["advanced_settings"])
            if isinstance(adv.get("fetch_policy"), dict):
                fp = dict(adv["fetch_policy"])
                fp.pop("disable_cache_fallback", None)
                adv["fetch_policy"] = fp
            parallel["advanced_settings"] = adv
        cleaned["parallel"] = parallel
    return _prune_empty_dicts(cleaned)


def search_context_hash(
    request: SearchRequest,
    *,
    provider_key: str,
) -> str:
    """Unified canonical hash of search filters, response shape, and provider routing.

    Excludes ``limit`` (for L1 superset slicing) and read-bypass-only flags so
    L1 exact and L2 semantic/BM25 lookups enforce identical binding, routing,
    shape, and filter isolation.
    """

    opts = (
        _strip_bypass_only_search_opts(
            request.provider_options.model_dump(
                mode="json", exclude_none=True, exclude_defaults=True
            )
        )
        if request.provider_options is not None
        else {}
    )
    is_fanout = request.fanout or request.routing.mode.value == "fanout"
    payload = {
        "provider_key": provider_key,
        "mode": request.mode,
        "extra_bundles": request.extra_bundles,
        "language": request.language.lower() if request.language else None,
        "country_code": request.country_code.upper() if request.country_code else None,
        "domains": sorted(d.strip().lower() for d in request.domains if d.strip()),
        "fanout": is_fanout,
        "routing_mode": "fanout" if is_fanout else request.routing.mode.value,
        "providers": sorted(request.routing.providers),
        "binding_id": str(request.routing.binding_id) if request.routing.binding_id else None,
        "provider_options": opts,
    }
    return _sha256_hex(_canonical_json(payload))


def exact_search_key(
    *,
    scope: str,
    normalized_query: str,
    context_hash: str,
) -> str:
    """Compute the L1 exact search cache key."""

    raw = f"{scope}|search|{normalized_query}|{context_hash}"
    return _sha256_hex(raw)


def fetch_extraction_profile_hash(request: FetchRequest, *, provider_key: str) -> str:
    """Canonical hash of fetch extraction & routing options (excluding ``max_chars``/bypass)."""

    opts = (
        request.provider_options.model_dump(mode="json", exclude_none=True, exclude_defaults=True)
        if request.provider_options is not None
        else {}
    )
    for section, drop_keys in (
        ("firecrawl", ("max_age", "min_age")),
        ("you", ("max_age",)),
        ("tinyfish", ("ttl", "if_none_match", "if_modified_since")),
        ("exa", ("max_age_hours",)),
        ("keenable", ("live",)),
    ):
        if isinstance(opts.get(section), dict):
            sub = dict(opts[section])
            for key in drop_keys:
                sub.pop(key, None)
            opts[section] = sub
    if isinstance(opts.get("parallel"), dict):
        parallel = dict(opts["parallel"])
        if isinstance(parallel.get("advanced_settings"), dict):
            adv = dict(parallel["advanced_settings"])
            if isinstance(adv.get("fetch_policy"), dict):
                fp = dict(adv["fetch_policy"])
                fp.pop("max_age_seconds", None)
                fp.pop("disable_cache_fallback", None)
                adv["fetch_policy"] = fp
            parallel["advanced_settings"] = adv
        opts["parallel"] = parallel
    opts = _prune_empty_dicts(opts)
    payload = {
        "provider_key": provider_key,
        "routing_mode": request.routing.mode.value,
        "providers": sorted(request.routing.providers),
        "binding_id": str(request.routing.binding_id) if request.routing.binding_id else None,
        "json_extract": request.json_extract,
        "enhanced": request.enhanced,
        "pdf_pages": request.pdf_pages,
        "provider_options": opts,
    }
    return _sha256_hex(_canonical_json(payload))


def document_fetch_key(
    *,
    scope: str,
    canonical_url: str,
    extraction_profile_hash: str,
) -> str:
    """Compute the L3 canonical URL/document cache key."""

    return _sha256_hex(f"{scope}|fetch|{canonical_url}|{extraction_profile_hash}")


def _search_hard_bypass_reason(request: SearchRequest, policy: EffectiveCachePolicy) -> str | None:
    if not policy.cache_enabled:
        return "cache_disabled"
    if policy.cache_ttl_seconds <= 0:
        return "ttl_zero"
    sensitive = detect_sensitive_text(request.query)
    if sensitive is not None:
        return sensitive
    opts = request.provider_options
    if opts is None:
        return None
    if opts.exa is not None and (
        opts.exa.compliance == "hipaa"
        or (opts.exa.contents is not None and opts.exa.contents.compliance == "hipaa")
    ):
        return "compliance:hipaa"
    if opts.firecrawl is not None:
        if opts.firecrawl.enterprise and "zdr" in opts.firecrawl.enterprise:
            return "compliance:zdr"
        scrape = opts.firecrawl.scrape_options
        if scrape is not None:
            reason = _firecrawl_scrape_hard_bypass(scrape)
            if reason is not None:
                return reason
    return None


def _firecrawl_scrape_hard_bypass(scrape: Any) -> str | None:
    if scrape.zero_data_retention is True:
        return "compliance:zdr"
    if scrape.store_in_cache is False:
        return "provider_opt:store_in_cache_false"
    if scrape.headers or scrape.actions or scrape.profile is not None:
        return "stateful_fetch"
    return None


def _search_read_bypass_reason(request: SearchRequest) -> str | None:
    opts = request.provider_options
    if opts is None:
        return None
    if opts.brave is not None and opts.brave.no_cache is True:
        return "caller:no_cache"
    if (
        opts.you is not None
        and opts.you.extraction is not None
        and opts.you.extraction.source == "fetch"
    ):
        return "caller:you_live_fetch"
    if (
        opts.parallel is not None
        and opts.parallel.advanced_settings is not None
        and opts.parallel.advanced_settings.fetch_policy is not None
        and opts.parallel.advanced_settings.fetch_policy.disable_cache_fallback is True
    ):
        return "caller:disable_cache_fallback"
    if (
        opts.exa is not None
        and opts.exa.contents is not None
        and opts.exa.contents.max_age_hours == 0
    ):
        return "caller:max_age_zero"
    return None


def _firecrawl_has_news_source(firecrawl: Any) -> bool:
    if firecrawl is None or not firecrawl.sources:
        return False
    return any((src if isinstance(src, str) else src.type) == "news" for src in firecrawl.sources)


def _tinyfish_has_tight_recency(tinyfish: Any) -> bool:
    if tinyfish is None:
        return False
    return bool(
        tinyfish.domain_type == "news"
        or (tinyfish.recency_minutes is not None and tinyfish.recency_minutes <= 1440)
    )


def _tavily_has_tight_recency(tavily: Any) -> bool:
    if tavily is None:
        return False
    return bool(
        getattr(tavily, "topic", None) == "news"
        or getattr(tavily, "time_range", None) in ("day", "d")
    )


def _has_tight_recency_filter(request: SearchRequest) -> bool:
    opts = request.provider_options
    if opts is None:
        return False
    return any(
        (
            opts.brave is not None and opts.brave.freshness in ("pd", "day", "hour"),
            opts.exa is not None and opts.exa.category == "news",
            _firecrawl_has_news_source(opts.firecrawl),
            _tinyfish_has_tight_recency(opts.tinyfish),
            _tavily_has_tight_recency(opts.tavily),
            opts.you is not None and opts.you.freshness in ("day", "hour"),
        )
    )


def _as_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def classify_query_heuristic(
    query: str,
    *,
    policy: EffectiveCachePolicy,
    tight_recency: bool = False,
    published_dates: tuple[datetime, ...] = (),
    result_domains: tuple[str, ...] = (),
    now: datetime | None = None,
) -> ClassificationResult:
    """Sub-millisecond deterministic query volatility classifier.

    Maintains monotonic TTL ordering:
    ``REALTIME (<= 120s) <= DYNAMIC (<= cache_ttl_seconds) <= SEMI_STATIC (cache_ttl_seconds)
    <= EVERGREEN``.
    """

    now = _as_utc(now) if now is not None else datetime.now(UTC)
    base_ttl = max(0, policy.cache_ttl_seconds)
    if tight_recency or _REALTIME_RE.search(query):
        ttl = min(base_ttl, _REALTIME_MAX_L1_TTL_SECONDS)
        return ClassificationResult(
            category=CacheVolatilityTier.REALTIME,
            sub_category="live_or_recency_query",
            recommended_ttl_seconds=ttl,
            confidence=0.92,
            source=ClassifierBackendKind.HEURISTIC,
            reason="Explicit recency filter or real-time query trigger detected.",
            cacheable=ttl > 0,
        )
    recent_cutoff = now - timedelta(days=3)
    recent_hits = sum(1 for dt in published_dates if _as_utc(dt) >= recent_cutoff)
    news_hits = sum(1 for dom in result_domains if dom.lower() in _NEWS_DOMAINS)
    if recent_hits >= 2 or news_hits >= 2 or _DYNAMIC_RE.search(query):
        ttl = min(base_ttl, policy.cache_ttl_dynamic_seconds)
        return ClassificationResult(
            category=CacheVolatilityTier.DYNAMIC,
            sub_category="news_or_release",
            recommended_ttl_seconds=ttl,
            confidence=0.84,
            source=ClassifierBackendKind.HEURISTIC,
            reason="Recent publication timestamps, news sources, or release/pricing keywords.",
            cacheable=ttl > 0,
        )
    if _EVERGREEN_RE.search(query):
        ttl = 0 if base_ttl <= 0 else max(base_ttl, policy.cache_ttl_evergreen_seconds)
        return ClassificationResult(
            category=CacheVolatilityTier.EVERGREEN,
            sub_category="reference_or_concept",
            recommended_ttl_seconds=ttl,
            confidence=0.85,
            source=ClassifierBackendKind.HEURISTIC,
            reason="Reference, conceptual, algorithmic, or historical query pattern.",
            cacheable=ttl > 0,
        )
    return ClassificationResult(
        category=CacheVolatilityTier.SEMI_STATIC,
        sub_category="general_web",
        recommended_ttl_seconds=base_ttl,
        confidence=0.72,
        source=ClassifierBackendKind.HEURISTIC,
        reason="General commercial/documentation web query.",
        cacheable=base_ttl > 0,
    )


def evaluate_search_policy(
    request: SearchRequest,
    *,
    policy: EffectiveCachePolicy,
    account_id: UUID,
    project_id: UUID,
) -> CachePolicyDecision:
    """Evaluate compliance, scoping, volatility, and bypasses for a SearchRequest."""

    hard = _search_hard_bypass_reason(request, policy)
    if hard is not None:
        return CachePolicyDecision(allow_read=False, allow_write=False, bypass_reason=hard)
    read_scopes, write_scope = resolve_scope_keys(
        scope=policy.cache_scope, account_id=account_id, project_id=project_id
    )
    tight = _has_tight_recency_filter(request)
    classification = classify_query_heuristic(request.query, policy=policy, tight_recency=tight)
    read_bypass = _search_read_bypass_reason(request)
    allow_semantic = (
        policy.cache_semantic_enabled
        and read_bypass is None
        and classification.category is not CacheVolatilityTier.REALTIME
    )
    return CachePolicyDecision(
        allow_read=read_bypass is None,
        allow_write=True,
        bypass_reason=read_bypass,
        effective_ttl_seconds=max(0, classification.recommended_ttl_seconds),
        allow_semantic=allow_semantic,
        category=classification.category,
        read_scopes=read_scopes,
        write_scope=write_scope,
    )


def _fetch_caller_max_age(request: FetchRequest) -> int | None:
    opts = request.provider_options
    if opts is None:
        return None
    candidates: list[int] = []
    if opts.firecrawl is not None and opts.firecrawl.max_age is not None:
        raw_age = opts.firecrawl.max_age
        candidates.append(raw_age // 1000 if raw_age > 86400 else raw_age)
    if opts.you is not None and opts.you.max_age is not None:
        candidates.append(opts.you.max_age)
    if opts.tinyfish is not None and opts.tinyfish.ttl is not None:
        candidates.append(opts.tinyfish.ttl)
    if opts.exa is not None and opts.exa.max_age_hours is not None and opts.exa.max_age_hours >= 0:
        candidates.append(opts.exa.max_age_hours * 3600)
    if (
        opts.parallel is not None
        and opts.parallel.advanced_settings is not None
        and opts.parallel.advanced_settings.fetch_policy is not None
        and opts.parallel.advanced_settings.fetch_policy.max_age_seconds is not None
    ):
        candidates.append(opts.parallel.advanced_settings.fetch_policy.max_age_seconds)
    return min(candidates) if candidates else None


def _fetch_hard_bypass_reason(request: FetchRequest, policy: EffectiveCachePolicy) -> str | None:
    if not policy.cache_enabled:
        return "cache_disabled"
    if policy.fetch_cache_ttl_seconds <= 0:
        return "ttl_zero"
    if request.zero_data_retention:
        return "compliance:zdr"
    sensitive = detect_sensitive_url(str(request.url))
    if sensitive is not None:
        return sensitive
    opts = request.provider_options
    if opts is None:
        return None
    if opts.exa is not None and opts.exa.compliance == "hipaa":
        return "compliance:hipaa"
    if opts.firecrawl is not None:
        return _firecrawl_scrape_hard_bypass(opts.firecrawl)
    return None


def _fetch_read_bypass_reason(request: FetchRequest, caller_max_age: int | None) -> str | None:
    if caller_max_age == 0:
        return "caller:max_age_zero"
    opts = request.provider_options
    if opts is None:
        return None
    if opts.keenable is not None and opts.keenable.live is True:
        return "caller:keenable_live"
    if opts.tinyfish is not None and opts.tinyfish.if_modified_since:
        return "caller:if_modified_since"
    if (
        opts.parallel is not None
        and opts.parallel.advanced_settings is not None
        and opts.parallel.advanced_settings.fetch_policy is not None
        and opts.parallel.advanced_settings.fetch_policy.disable_cache_fallback is True
    ):
        return "caller:disable_cache_fallback"
    return None


def evaluate_fetch_policy(
    request: FetchRequest,
    *,
    policy: EffectiveCachePolicy,
    account_id: UUID,
    project_id: UUID,
) -> CachePolicyDecision:
    """Evaluate compliance, scoping, max-age, and bypasses for a FetchRequest."""

    hard = _fetch_hard_bypass_reason(request, policy)
    if hard is not None:
        return CachePolicyDecision(allow_read=False, allow_write=False, bypass_reason=hard)
    read_scopes, write_scope = resolve_scope_keys(
        scope=policy.cache_scope, account_id=account_id, project_id=project_id
    )
    caller_max_age = _fetch_caller_max_age(request)
    read_bypass = _fetch_read_bypass_reason(request, caller_max_age)
    return CachePolicyDecision(
        allow_read=read_bypass is None,
        allow_write=True,
        bypass_reason=read_bypass,
        effective_ttl_seconds=policy.fetch_cache_ttl_seconds,
        allow_semantic=False,
        category=CacheVolatilityTier.SEMI_STATIC,
        read_scopes=read_scopes,
        write_scope=write_scope,
        caller_max_age_seconds=caller_max_age,
    )


def _lexical_signature(query: str) -> dict[str, frozenset[str]]:
    lower = query.lower()
    words = frozenset(re.findall(r"[a-z]+", lower))
    return {
        "versions": frozenset(m.lower() for m in _VERSION_RE.findall(query)),
        "years": frozenset(_YEAR_RE.findall(query)),
        "cves": frozenset(m.upper() for m in _CVE_RE.findall(query)),
        "errors": frozenset(
            m.upper().replace(" ", "")
            for m in (*_ERROR_CODE_RE.findall(query), *_POSIX_ERRNO_RE.findall(query))
        ),
        "numbers": frozenset(_NUMBER_RE.findall(query)),
        "quotes": frozenset(m.strip().lower() for m in _QUOTED_RE.findall(query)),
        "operators": frozenset(m.lower() for m in _OPERATOR_RE.findall(query)),
        "negations": words & _NEGATION_TOKENS,
    }


def passes_lexical_entity_guard(incoming_query: str, cached_query: str) -> bool:
    """Stage 2 deterministic equivalence guard (<0.5 ms).

    Blocks semantic/BM25 false positives whenever version strings, years, CVEs,
    error codes, numbers, quoted phrases, search operators, or negation tokens
    differ between ``incoming_query`` and ``cached_query``.
    """

    return _lexical_signature(incoming_query) == _lexical_signature(cached_query)


def is_cacheable_search_response(response: SearchResponse) -> bool:
    """Quality gate: never cache empty search responses or leaked secret tokens."""

    if not response.results:
        return False
    snippets = [f"{r.title} {r.snippet} {r.url}" for r in response.results]
    return detect_sensitive_items(snippets) is None


def is_cacheable_fetch_response(response: FetchResponse) -> bool:
    """Quality gate: never cache empty, soft-blocked/CAPTCHA, or secret-leaking pages."""

    doc = response.document
    if detect_soft_block_content(doc.content, title=doc.title) is not None:
        return False
    return detect_sensitive_items([doc.content[:8000]]) is None


def slice_search_response(response: SearchResponse, *, limit: int) -> SearchResponse:
    """Slice a superset cached SearchResponse down to ``limit``."""

    if len(response.results) <= limit:
        return response
    return response.model_copy(update={"results": list(response.results[:limit])})


def slice_fetch_response(response: FetchResponse, *, max_chars: int | None) -> FetchResponse:
    """Slice a superset cached FetchResponse down to ``max_chars`` if requested."""

    if max_chars is None or len(response.document.content) <= max_chars:
        return response
    meta = dict(response.document.metadata)
    meta["truncated"] = True
    sliced_doc = response.document.model_copy(
        update={"content": response.document.content[:max_chars], "metadata": meta}
    )
    return response.model_copy(update={"document": sliced_doc})


def stamp_search_cache_info(
    response: SearchResponse,
    *,
    cached: bool,
    tier: CacheHitTier,
    now: datetime,
    cached_at: datetime | None = None,
    ttl_seconds: int | None = None,
    category: CacheVolatilityTier | None = None,
    similarity: float | None = None,
    matched_query: str | None = None,
    estimated_savings_usd: Decimal | None = None,
    bypass_reason: str | None = None,
    model_inference_ms: float | None = None,
) -> SearchResponse:
    """Attach response-level AND per-item cache provenance to a SearchResponse."""

    age = compute_age_seconds(cached_at, now) if cached and cached_at is not None else None
    item_info = ItemCacheInfo(
        cached=cached,
        tier=tier if cached else None,
        cached_at=cached_at if cached else None,
        age_seconds=age,
        category=category if cached else None,
        similarity=similarity if cached else None,
        matched_query=matched_query if cached else None,
    )
    stamped_results: list[SearchResult] = [
        item.model_copy(update={"cache": item_info}) for item in response.results
    ]
    cached_count = sum(1 for item in stamped_results if item.cache and item.cache.cached)
    resp_info = ResponseCacheInfo(
        cached=cached,
        tier=tier,
        cached_at=cached_at if cached else None,
        age_seconds=age,
        ttl_seconds=ttl_seconds,
        category=category,
        similarity=similarity,
        matched_query=matched_query,
        cached_item_count=cached_count,
        live_item_count=len(stamped_results) - cached_count,
        estimated_savings_usd=estimated_savings_usd,
        bypass_reason=bypass_reason,
        model_inference_ms=model_inference_ms,
    )
    return response.model_copy(update={"results": stamped_results, "cache": resp_info})


def stamp_fetch_cache_info(
    response: FetchResponse,
    *,
    cached: bool,
    tier: CacheHitTier,
    now: datetime,
    cached_at: datetime | None = None,
    ttl_seconds: int | None = None,
    category: CacheVolatilityTier | None = None,
    estimated_savings_usd: Decimal | None = None,
    bypass_reason: str | None = None,
    etag: str | None = None,
) -> FetchResponse:
    """Attach response-level cache provenance to a FetchResponse."""

    age = compute_age_seconds(cached_at, now) if cached and cached_at is not None else None
    resp_info = ResponseCacheInfo(
        cached=cached,
        tier=tier,
        cached_at=cached_at if cached else None,
        age_seconds=age,
        ttl_seconds=ttl_seconds,
        category=category,
        cached_item_count=1 if cached else 0,
        live_item_count=0 if cached else 1,
        estimated_savings_usd=estimated_savings_usd,
        bypass_reason=bypass_reason,
        etag=etag,
    )
    return response.model_copy(update={"cache": resp_info})


def canonical_fetch_url(request: FetchRequest) -> str:
    """Return canonical URL for L3 caching using shared aggregation logic."""

    return canonicalize_url(request.url)


__all__ = [
    "canonical_fetch_url",
    "classify_query_heuristic",
    "document_fetch_key",
    "embedding_fingerprint",
    "evaluate_fetch_policy",
    "evaluate_search_policy",
    "exact_search_key",
    "fetch_extraction_profile_hash",
    "is_cacheable_fetch_response",
    "is_cacheable_search_response",
    "normalize_query",
    "passes_lexical_entity_guard",
    "resolve_scope_keys",
    "search_context_hash",
    "slice_fetch_response",
    "slice_search_response",
    "stamp_fetch_cache_info",
    "stamp_search_cache_info",
]
