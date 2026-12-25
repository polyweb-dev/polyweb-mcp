"""Pure caching policy: normalization, canonical keys, scope resolution, CacheMode, and bypasses.

Pure, deterministic request-side caching rules (no DB/network I/O): query/URL
normalization, tenant-isolated scopes, SEC-05 selective pruning, and ``CacheMode``.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from typing import Any, Final
from uuid import UUID

from pydantic import AnyHttpUrl

from polyweb.infrastructure.cache_scrubber import detect_sensitive_text, detect_sensitive_url
from polyweb.infrastructure.trace_payloads import _request_is_zdr
from polyweb.models import provider_options as po
from polyweb.models.cache import (
    CacheMode,
    CachePolicyDecision,
    CacheScope,
    CacheVolatilityTier,
    ClassificationResult,
    EffectiveCachePolicy,
)
from polyweb.models.contracts import FetchRequest, RoutingPreference, SearchRequest
from polyweb.services import scrapecreators_cache as sc
from polyweb.services.aggregation import canonicalize_url

type _ParallelOpts = po.ParallelSearchOptions | po.ParallelFetchOptions | None
type _ProviderOpts = po.SearchProviderOptions | po.FetchProviderOptions | None

_NORMALIZATION_VERSION: Final[str] = "v1"
_WS_RE: Final[re.Pattern[str]] = re.compile(r"\s+")
_HEX16_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{16}\Z")
_PARALLEL_PATHS = (
    "parallel.advanced_settings.fetch_policy.max_age_seconds "
    "parallel.advanced_settings.fetch_policy.disable_cache_fallback"
)


def _split_paths(spec: str) -> tuple[tuple[str, ...], ...]:
    return tuple(tuple(path.split(".")) for path in spec.split())


_SEARCH_STRIP_PATHS: Final = _split_paths(
    "brave.no_cache exa.contents.max_age_hours "
    f"firecrawl.scrape_options.max_age firecrawl.scrape_options.min_age {_PARALLEL_PATHS}"
)
_FETCH_STRIP_PATHS: Final = _split_paths(
    "firecrawl.max_age firecrawl.min_age you.max_age tinyfish.ttl tinyfish.if_none_match "
    "tinyfish.if_modified_since exa.max_age_hours keenable.live scrapecreators.cache_max_age "
    f"{_PARALLEL_PATHS}"
)


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _hash_payload(payload: dict[str, Any]) -> str:
    return _sha256_hex(json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str))


def normalize_query(query: str) -> str:
    """Normalize a search query deterministically while preserving quotes and operators."""
    text = _WS_RE.sub(" ", unicodedata.normalize("NFKC", query).strip().lower())
    if text.endswith("?") and (stripped := text.rstrip("?").strip()):
        return stripped
    return text


def embedding_fingerprint(
    *, model_id: str | None, dimensions: int, normalization_version: str = _NORMALIZATION_VERSION
) -> str | None:
    """Return an isolated vector-space fingerprint for ``(model, dims, norm)``."""
    if not model_id or not model_id.strip():
        return None
    return _sha256_hex(f"{model_id.strip()}|{dimensions}|{normalization_version}|cosine")[:16]


def resolve_qdrant_collection_name(base_collection: str, embedding_fingerprint: str | None) -> str:
    """Return the fingerprint-scoped Qdrant collection name (``<= 128`` chars)."""
    if not (fp := (embedding_fingerprint or "").strip()):
        return base_collection
    sfx = fp if _HEX16_RE.fullmatch(fp) else _sha256_hex(fp)[:16]
    return f"{base_collection[:111].rstrip('._-') or 'c'}_{sfx}"


def canonicalize_cache_url(url: str | AnyHttpUrl) -> str:
    """Return a canonical URL for caching, falling back safely on malformed IPv6 URLs."""
    raw = str(url).strip()
    try:
        return canonicalize_url(raw)
    except ValueError:
        return raw


def canonical_fetch_url(request: FetchRequest, *, provider_key: str = "") -> str:
    """Return canonical URL for L3 caching, normalizing ScrapeCreators platform aliases."""
    if sc.request_uses_scrapecreators(request, provider_key=provider_key):
        return sc.canonicalize_scrapecreators_fetch_url(str(request.url))
    return canonicalize_cache_url(request.url)


def resolve_scope_keys(
    *, scope: CacheScope, account_id: UUID, project_id: UUID
) -> tuple[tuple[str, ...], str]:
    """Return ``(read_scopes_in_priority_order, write_scope)`` with tenant isolation."""
    if not isinstance(account_id, UUID) or not isinstance(project_id, UUID):
        raise TypeError("account_id and project_id must be UUID instances")
    resolved_scope = CacheScope(scope)
    proj_scope = f"project:{account_id}:{project_id}"
    acct_scope = f"account:{account_id}"
    if resolved_scope == CacheScope.PROJECT:
        return (proj_scope,), proj_scope
    if resolved_scope == CacheScope.PROJECT_PRIVATE_WRITE:
        return (proj_scope, acct_scope), proj_scope
    if resolved_scope == CacheScope.ACCOUNT:
        return (acct_scope,), acct_scope
    raise ValueError(f"unsupported cache scope: {resolved_scope!r}")


def _strip_path(mapping: dict[str, Any], path: tuple[str, ...]) -> tuple[dict[str, Any], bool]:
    """Remove ``path`` from ``mapping`` and prune ancestors ONLY if stripping emptied them."""
    head = path[0]
    if head not in mapping:
        return mapping, False
    if len(path) == 1:
        return {k: v for k, v in mapping.items() if k != head}, True
    updated_child, removed = _strip_path(mapping[head], path[1:])
    if not removed:
        return mapping, False
    updated = {k: v for k, v in mapping.items() if k != head}
    if updated_child:
        updated[head] = updated_child
    return updated, True


def _strip_option_paths(opts: _ProviderOpts, paths: tuple[tuple[str, ...], ...]) -> dict[str, Any]:
    if opts is None:
        return {}
    cleaned: dict[str, Any] = opts.model_dump(mode="json", exclude_none=True, exclude_defaults=True)
    for path in paths:
        cleaned, _ = _strip_path(cleaned, path)
    return cleaned


def _routing_fields(
    r: RoutingPreference, provider_key: str, fanout: bool = False
) -> dict[str, Any]:
    return {
        "provider_key": provider_key,
        "routing_mode": "fanout" if fanout else r.mode.value,
        "providers": sorted(r.providers),
        "binding_id": str(r.binding_id) if r.binding_id else None,
    }


def search_context_hash(request: SearchRequest, *, provider_key: str) -> str:
    """Unified canonical hash of search filters, shape, and routing (excludes limit/bypass)."""
    is_fanout = request.fanout or request.routing.mode.value == "fanout"
    provider_opts = _strip_option_paths(request.provider_options, _SEARCH_STRIP_PATHS)
    payload: dict[str, Any] = {
        **_routing_fields(request.routing, provider_key, fanout=is_fanout),
        "mode": request.mode,
        "extra_bundles": request.extra_bundles,
        "language": request.language.lower() if request.language else None,
        "country_code": request.country_code.upper() if request.country_code else None,
        "domains": sorted({d.strip().lower() for d in request.domains if d.strip()}),
        "fanout": is_fanout,
        "provider_options": provider_opts,
    }
    if sc.request_uses_scrapecreators(request, provider_key=provider_key):
        norm_opts, route_id = sc.normalize_scrapecreators_profile_options(provider_opts, request)
        payload["provider_options"] = norm_opts
        if route_id is not None:
            payload["scrapecreators_route"] = route_id
    return _hash_payload(payload)


def exact_search_key(*, scope: str, normalized_query: str, context_hash: str) -> str:
    """Compute the L1 exact search cache key."""
    return _sha256_hex(f"{scope}|search|{normalized_query}|{context_hash}")


def fetch_extraction_profile_hash(request: FetchRequest, *, provider_key: str) -> str:
    """Canonical hash of fetch extraction & routing options (excludes max_chars/bypass)."""
    provider_opts = _strip_option_paths(request.provider_options, _FETCH_STRIP_PATHS)
    payload: dict[str, Any] = {
        **_routing_fields(request.routing, provider_key),
        "json_extract": request.json_extract,
        "enhanced": request.enhanced,
        "pdf_pages": request.pdf_pages,
        "provider_options": provider_opts,
    }
    if sc.request_uses_scrapecreators(request, provider_key=provider_key):
        norm_opts, route_id = sc.normalize_scrapecreators_profile_options(provider_opts, request)
        payload["provider_options"] = norm_opts
        if route_id is not None:
            payload["scrapecreators_route"] = route_id
    return _hash_payload(payload)


def document_fetch_key(*, scope: str, canonical_url: str, extraction_profile_hash: str) -> str:
    """Compute the L3 canonical URL/document cache key."""
    return _sha256_hex(f"{scope}|fetch|{canonical_url}|{extraction_profile_hash}")


def _exa_max_age(contents: po.ExaContentsOptions | None) -> int | None:
    hours = contents.max_age_hours if contents is not None else None
    return None if hours is None or hours < 0 else hours * 3600


def _fc_max_age(scrape: po.FirecrawlScrapeOptions | None) -> int | None:
    age = scrape.max_age if scrape is not None else None
    return None if age is None else age // 1000


def _parallel_fp(parallel: _ParallelOpts) -> po.ParallelFetchPolicy | None:
    adv = parallel.advanced_settings if parallel is not None else None
    return adv.fetch_policy if adv is not None else None


def _parallel_disables_cache(parallel: _ParallelOpts) -> bool:
    fp = _parallel_fp(parallel)
    return fp is not None and fp.disable_cache_fallback is True


def _min_optional(*values: int | None) -> int | None:
    return min((v for v in values if v is not None), default=None)


def _firecrawl_scrape_hard_bypass(scrape: po.FirecrawlScrapeOptions) -> str | None:
    if scrape.store_in_cache is False:
        return "provider_opt:store_in_cache_false"
    if scrape.headers or scrape.actions or scrape.profile is not None:
        return "stateful_fetch"
    return None


def _firecrawl_search_hard_bypass(fc: po.FirecrawlSearchOptions | None) -> str | None:
    if fc is None:
        return None
    return _firecrawl_scrape_hard_bypass(fc.scrape_options) if fc.scrape_options else None


def _search_provider_hard_bypass(opts: po.SearchProviderOptions | None) -> str | None:
    if opts is None:
        return None
    exa = opts.exa
    if exa and "hipaa" in (exa.compliance, exa.contents.compliance if exa.contents else None):
        return "compliance:hipaa"
    if fc_reason := _firecrawl_search_hard_bypass(opts.firecrawl):
        return fc_reason
    # source="fetch" bypasses reads and stays in context_hash; hard-bypass avoids dead writes.
    if opts.you and opts.you.extraction and opts.you.extraction.source == "fetch":
        return "caller:you_live_fetch"
    return None


def _search_hard_bypass_reason(request: SearchRequest, policy: EffectiveCachePolicy) -> str | None:
    if not policy.cache_enabled:
        return "cache_disabled"
    if policy.cache_ttl_seconds <= 0:
        return "ttl_zero"
    if sensitive := detect_sensitive_text(request.query):
        return sensitive
    if _request_is_zdr(request):
        return "compliance:zdr"
    return _search_provider_hard_bypass(request.provider_options)


def _search_caller_max_age(opts: po.SearchProviderOptions | None) -> int | None:
    if opts is None:
        return None
    fp = _parallel_fp(opts.parallel)
    return _min_optional(
        _exa_max_age(opts.exa.contents if opts.exa else None),
        _fc_max_age(opts.firecrawl.scrape_options if opts.firecrawl else None),
        fp.max_age_seconds if fp else None,
    )


def _search_read_bypass_reason(opts: po.SearchProviderOptions | None) -> str | None:
    if opts is None:
        return None
    if opts.brave is not None and opts.brave.no_cache is True:
        return "caller:no_cache"
    return "caller:disable_cache_fallback" if _parallel_disables_cache(opts.parallel) else None


def _fetch_hard_bypass_reason(
    request: FetchRequest, policy: EffectiveCachePolicy, *, provider_key: str = ""
) -> str | None:
    if not policy.cache_enabled:
        return "cache_disabled"
    if policy.fetch_cache_ttl_seconds <= 0:
        return "ttl_zero"
    if (
        sc.request_uses_scrapecreators(request, provider_key=provider_key)
        and policy.scrapecreators_fetch_cache_ttl_seconds <= 0
    ):
        return "ttl_zero"
    if _request_is_zdr(request):
        return "compliance:zdr"
    if sensitive := detect_sensitive_url(str(request.url)):
        return sensitive
    if (opts := request.provider_options) is None:
        return None
    if opts.exa is not None and opts.exa.compliance == "hipaa":
        return "compliance:hipaa"
    return _firecrawl_scrape_hard_bypass(opts.firecrawl) if opts.firecrawl is not None else None


def _fetch_caller_max_age(opts: po.FetchProviderOptions | None) -> int | None:
    if opts is None:
        return None
    fp = _parallel_fp(opts.parallel)
    return _min_optional(
        _fc_max_age(opts.firecrawl),
        opts.you.max_age if opts.you is not None else None,
        opts.tinyfish.ttl if opts.tinyfish is not None else None,
        _exa_max_age(opts.exa),
        fp.max_age_seconds if fp is not None else None,
        sc.scrapecreators_cache_max_age_seconds(opts.scrapecreators),
    )


def _fetch_read_bypass_reason(opts: po.FetchProviderOptions | None) -> str | None:
    if opts is None:
        return None
    if opts.keenable is not None and opts.keenable.live is True:
        return "caller:keenable_live"
    if opts.tinyfish is not None and opts.tinyfish.if_modified_since:
        return "caller:if_modified_since"
    return "caller:disable_cache_fallback" if _parallel_disables_cache(opts.parallel) else None


def _bypass_decision(
    cache_mode: CacheMode, reason: str, caller_max_age: int | None = None
) -> CachePolicyDecision:
    return CachePolicyDecision(
        allow_read=False,
        allow_write=False,
        allow_upstream=cache_mode is not CacheMode.CACHED,
        cache_mode=cache_mode,
        bypass_reason=reason,
        caller_max_age_seconds=caller_max_age,
    )


def _finalize_decision(
    cache_mode: CacheMode,
    read_bypass: str | None,
    scope_ctx: tuple[CacheScope, UUID, UUID],
    ttl: int,
    max_age: int | None,
    *,
    can_write: bool = True,
    allow_semantic: bool = False,
    category: CacheVolatilityTier = CacheVolatilityTier.SEMI_STATIC,
) -> CachePolicyDecision:
    if max_age == 0:
        read_bypass = "caller:max_age_zero"
    allow_upstream = cache_mode is not CacheMode.CACHED
    allow_write = allow_upstream and can_write
    if read_bypass is not None and not allow_write:
        return _bypass_decision(cache_mode, read_bypass, max_age)
    scope, account_id, project_id = scope_ctx
    read_scopes, write_scope = resolve_scope_keys(
        scope=scope, account_id=account_id, project_id=project_id
    )
    allow_read = read_bypass is None
    return CachePolicyDecision(
        allow_read=allow_read,
        allow_write=allow_write,
        allow_upstream=allow_upstream,
        cache_mode=cache_mode,
        bypass_reason=read_bypass,
        effective_ttl_seconds=ttl,
        allow_semantic=allow_read and allow_semantic,
        category=category,
        read_scopes=read_scopes if allow_read else (),
        write_scope=write_scope if allow_write else "",
        caller_max_age_seconds=max_age,
    )


def _disables_semantic_lookup(request: SearchRequest, *, provider_key: str = "") -> bool:
    """SEC-05: disable L2 semantic matching for paginated, geo, or resource-specific queries."""
    if sc.scrapecreators_disables_semantic_lookup(request, provider_key=provider_key):
        return True
    opts = request.provider_options
    serper = opts.serper if opts is not None else None
    if serper is None:
        return False
    return any(
        value is not None
        for value in (serper.page, serper.gl, serper.hl, serper.location, serper.ll)
    )


def evaluate_search_policy(
    request: SearchRequest,
    *,
    policy: EffectiveCachePolicy,
    account_id: UUID,
    project_id: UUID,
    classification: ClassificationResult | None = None,
    provider_key: str = "",
) -> CachePolicyDecision:
    """Evaluate cache mode, compliance, scoping, and bypasses for a SearchRequest."""
    if request.cache_mode is CacheMode.LIVE:
        return _bypass_decision(CacheMode.LIVE, "cache_mode_live")
    if hard := _search_hard_bypass_reason(request, policy):
        return _bypass_decision(request.cache_mode, hard)
    cls, opts = classification, request.provider_options
    cat = cls.category if cls is not None else CacheVolatilityTier.SEMI_STATIC
    ttl = max(0, cls.recommended_ttl_seconds) if cls is not None else policy.cache_ttl_seconds
    uses_sc = sc.request_uses_scrapecreators(request, provider_key=provider_key)
    if uses_sc:
        ttl = min(ttl, sc.SCRAPECREATORS_SEARCH_MAX_TTL_SECONDS)
    effective_scope = CacheScope.PROJECT if uses_sc else policy.cache_scope
    return _finalize_decision(
        request.cache_mode,
        _search_read_bypass_reason(opts),
        (effective_scope, account_id, project_id),
        ttl,
        _search_caller_max_age(opts),
        can_write=ttl > 0 and (cls is None or cls.cacheable),
        allow_semantic=(
            policy.cache_semantic_enabled
            and cat is not CacheVolatilityTier.REALTIME
            and not _disables_semantic_lookup(request, provider_key=provider_key)
        ),
        category=cat,
    )


def evaluate_fetch_policy(
    request: FetchRequest,
    *,
    policy: EffectiveCachePolicy,
    account_id: UUID,
    project_id: UUID,
    provider_key: str = "",
) -> CachePolicyDecision:
    """Evaluate cache mode, compliance, scoping, max-age, and bypasses for a FetchRequest."""
    if request.cache_mode is CacheMode.LIVE:
        return _bypass_decision(CacheMode.LIVE, "cache_mode_live")
    if hard := _fetch_hard_bypass_reason(request, policy, provider_key=provider_key):
        return _bypass_decision(request.cache_mode, hard)
    opts = request.provider_options
    uses_sc = sc.request_uses_scrapecreators(request, provider_key=provider_key)
    effective_scope = CacheScope.PROJECT if uses_sc else policy.cache_scope
    effective_ttl = (
        policy.scrapecreators_fetch_cache_ttl_seconds if uses_sc else policy.fetch_cache_ttl_seconds
    )
    return _finalize_decision(
        request.cache_mode,
        _fetch_read_bypass_reason(opts),
        (effective_scope, account_id, project_id),
        effective_ttl,
        _fetch_caller_max_age(opts),
    )


__all__ = [
    "canonical_fetch_url",
    "canonicalize_cache_url",
    "document_fetch_key",
    "embedding_fingerprint",
    "evaluate_fetch_policy",
    "evaluate_search_policy",
    "exact_search_key",
    "fetch_extraction_profile_hash",
    "normalize_query",
    "resolve_qdrant_collection_name",
    "resolve_scope_keys",
    "search_context_hash",
]
