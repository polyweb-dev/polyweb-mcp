"""Pure Pydantic contracts for Polyweb's tiered search and fetch caching.

Pure foundation models: no database, HTTP, transport, or vendor SDK imports.
Every cache tier (L1 exact, L2 semantic/BM25/hybrid, L3 canonical URL fetch),
response/item provenance marker, volatility category, governance scope, cleanup
report, and metrics snapshot is typed here.
"""

from __future__ import annotations

import ipaddress
import socket
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any, Final
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_serializer


class _CacheBaseModel(BaseModel):
    """Frozen strict contract base for cache models (cycle-free foundation)."""

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        str_strip_whitespace=True,
        populate_by_name=True,
    )


class CacheHitTier(StrEnum):
    """Cache tier that answered (or skipped) one search or fetch request."""

    EXACT = "exact"
    SEMANTIC = "semantic"
    BM25 = "bm25"
    HYBRID = "hybrid"
    URL = "url"
    MISS = "miss"
    BYPASS = "bypass"


class CacheScope(StrEnum):
    """Isolation scope for cache reads and writes (never global across customers).

    Ordered strictest-first for ``SYSTEM_CONSTRAINED`` governance:
    ``project`` < ``project_private_write`` < ``account``.
    """

    PROJECT = "project"
    PROJECT_PRIVATE_WRITE = "project_private_write"
    ACCOUNT = "account"


#: Constraint order for :class:`CacheScope`, strictest first.
CACHE_SCOPE_CONSTRAINT_ORDER: Final[tuple[str, ...]] = (
    CacheScope.PROJECT.value,
    CacheScope.PROJECT_PRIVATE_WRITE.value,
    CacheScope.ACCOUNT.value,
)


class CacheVolatilityTier(StrEnum):
    """Freshness / persistence category assigned to a cached search or fetch entry."""

    REALTIME = "realtime"
    DYNAMIC = "dynamic"
    SEMI_STATIC = "semi_static"
    EVERGREEN = "evergreen"


class CacheBackendKind(StrEnum):
    """Pluggable vector/cache storage backend."""

    SQLITE = "sqlite"
    QDRANT = "qdrant"


class CacheRetrievalMode(StrEnum):
    """Candidate retrieval strategy for L2 search cache lookups."""

    EXACT_ONLY = "exact_only"
    DENSE = "dense"
    BM25 = "bm25"
    HYBRID = "hybrid"


class EmbeddingBackendKind(StrEnum):
    """Pluggable embedding provider protocol."""

    NONE = "none"
    OPENAI_COMPAT = "openai_compat"
    TEI = "tei"
    FASTEMBED = "fastembed"


class RerankBackendKind(StrEnum):
    """Pluggable HTTP reranker / equivalence verifier backend."""

    NONE = "none"
    TEI = "tei"
    COHERE_V2 = "cohere_v2"


class ClassifierBackendKind(StrEnum):
    """Query volatility classifier backend (runs asynchronously on writes)."""

    HEURISTIC = "heuristic"
    SYSTEMONE_MOCK = "systemone_mock"
    SYSTEMONE_HTTP = "systemone_http"


class ItemCacheInfo(_CacheBaseModel):
    """Per-item cache provenance attached to an individual search result.

    Enables mixed realtime + cached search responses where every result item
    explicitly states whether it was served from cache, from which tier, and
    how old the cached entry is.
    """

    cached: bool
    tier: CacheHitTier | None = None
    cached_at: AwareDatetime | None = None
    age_seconds: int | None = Field(default=None, ge=0)
    category: CacheVolatilityTier | None = None
    similarity: float | None = Field(default=None, ge=0.0, le=1.0)
    matched_query: str | None = None

    @model_serializer(mode="wrap")
    def _omit_empty(self, handler: Any) -> Any:
        payload = handler(self)
        for key in (
            "tier",
            "cached_at",
            "age_seconds",
            "category",
            "similarity",
            "matched_query",
        ):
            if payload.get(key) is None:
                payload.pop(key, None)
        return payload


class ResponseCacheInfo(_CacheBaseModel):
    """Response-level cache provenance for SearchResponse and FetchResponse."""

    cached: bool
    tier: CacheHitTier
    cached_at: AwareDatetime | None = None
    age_seconds: int | None = Field(default=None, ge=0)
    ttl_seconds: int | None = Field(default=None, ge=0)
    category: CacheVolatilityTier | None = None
    similarity: float | None = Field(default=None, ge=0.0, le=1.0)
    matched_query: str | None = None
    cached_item_count: int = Field(default=0, ge=0)
    live_item_count: int = Field(default=0, ge=0)
    estimated_savings_usd: Decimal | None = Field(default=None, ge=0)
    bypass_reason: str | None = None
    etag: str | None = None
    model_inference_ms: float | None = Field(default=None, ge=0.0)

    @model_serializer(mode="wrap")
    def _omit_empty(self, handler: Any) -> Any:
        payload = handler(self)
        for key in (
            "cached_at",
            "age_seconds",
            "ttl_seconds",
            "category",
            "similarity",
            "matched_query",
            "estimated_savings_usd",
            "bypass_reason",
            "etag",
            "model_inference_ms",
        ):
            if payload.get(key) is None:
                payload.pop(key, None)
        return payload


class EffectiveCachePolicy(_CacheBaseModel):
    """Resolved per-request cache policy combining system and project settings."""

    cache_enabled: bool = True
    cache_ttl_seconds: int = Field(default=300, ge=0, le=86400)
    fetch_cache_ttl_seconds: int = Field(default=3600, ge=0, le=86400)
    cache_scope: CacheScope = CacheScope.ACCOUNT
    cache_semantic_enabled: bool = False
    cache_similarity_threshold: float = Field(default=0.86, ge=0.5, le=0.99)
    cache_fast_accept_threshold: float = Field(default=0.96, ge=0.8, le=1.0)
    cache_rerank_verify: bool = True
    cache_rerank_threshold: float = Field(default=0.90, ge=0.5, le=0.99)
    cache_ttl_dynamic_seconds: int = Field(default=180, ge=0, le=86400)
    cache_ttl_evergreen_seconds: int = Field(default=604800, ge=0, le=2592000)

    # System-owned infrastructure configuration
    backend: CacheBackendKind = CacheBackendKind.SQLITE
    qdrant_url: str | None = None
    qdrant_collection: str = "polyweb_semantic_cache"
    retrieval_mode: CacheRetrievalMode = CacheRetrievalMode.HYBRID
    embedding_backend: EmbeddingBackendKind = EmbeddingBackendKind.NONE
    embedding_base_url: str | None = None
    embedding_model: str | None = None
    embedding_dimensions: int = Field(default=512, ge=64, le=4096)
    rerank_backend: RerankBackendKind = RerankBackendKind.NONE
    rerank_base_url: str | None = None
    rerank_model: str | None = None
    classifier_backend: ClassifierBackendKind = ClassifierBackendKind.HEURISTIC
    classifier_base_url: str | None = None
    classifier_model: str | None = None
    vault_revision: int = Field(default=0, ge=0)
    lookup_timeout_ms: int = Field(default=500, ge=20, le=5000)
    max_cache_bytes: int = Field(default=536_870_912, ge=1_048_576)
    max_entries: int = Field(default=50_000, ge=100)
    cleanup_interval_seconds: int = Field(default=300, ge=10, le=86400)


class CachePolicyDecision(_CacheBaseModel):
    """Result of evaluating compliance, bypass, scoping, and TTL rules for a request."""

    allow_read: bool
    allow_write: bool
    bypass_reason: str | None = None
    effective_ttl_seconds: int = Field(default=0, ge=0)
    allow_semantic: bool = False
    category: CacheVolatilityTier = CacheVolatilityTier.SEMI_STATIC
    read_scopes: tuple[str, ...] = ()
    write_scope: str = ""
    caller_max_age_seconds: int | None = None


class ExactCacheEntry(_CacheBaseModel):
    """Stored L1 exact search cache record."""

    cache_key: str
    scope: str
    project_id: UUID
    account_id: UUID
    operation: str
    provider: str
    normalized_query: str
    raw_query: str
    context_hash: str
    cached_limit: int = Field(ge=1)
    payload_json: str
    payload_bytes: int = Field(ge=0)
    category: CacheVolatilityTier = CacheVolatilityTier.SEMI_STATIC
    sub_category: str | None = None
    pinned: bool = False
    created_at: AwareDatetime
    expires_at: AwareDatetime
    last_accessed_at: AwareDatetime
    hit_count: int = Field(default=0, ge=0)
    estimated_unit_cost_usd: Decimal = Field(default=Decimal("0"), ge=0)


class DocumentCacheEntry(_CacheBaseModel):
    """Stored L3 canonical URL/document fetch cache record."""

    cache_key: str
    scope: str
    project_id: UUID
    account_id: UUID
    provider: str
    canonical_url: str
    extraction_profile_hash: str
    max_chars: int | None = None
    payload_json: str
    payload_bytes: int = Field(ge=0)
    etag: str | None = None
    category: CacheVolatilityTier = CacheVolatilityTier.SEMI_STATIC
    sub_category: str | None = None
    pinned: bool = False
    created_at: AwareDatetime
    expires_at: AwareDatetime
    last_accessed_at: AwareDatetime
    hit_count: int = Field(default=0, ge=0)
    estimated_unit_cost_usd: Decimal = Field(default=Decimal("0"), ge=0)


class SemanticPointer(_CacheBaseModel):
    """Pointers-only record stored in the vector backend (never duplicates payload)."""

    entry_id: str
    exact_key: str
    scope: str
    context_hash: str
    embedding_fingerprint: str
    normalized_query: str
    raw_query: str
    category: CacheVolatilityTier = CacheVolatilityTier.SEMI_STATIC
    pinned: bool = False
    created_at_epoch: int = 0
    expires_at_epoch: int


class SemanticMatch(_CacheBaseModel):
    """One candidate returned by dense vector search."""

    entry_id: str
    exact_key: str
    scope: str
    normalized_query: str
    raw_query: str
    score: float
    category: CacheVolatilityTier = CacheVolatilityTier.SEMI_STATIC


class SparseMatch(_CacheBaseModel):
    """One candidate returned by lexical BM25 / sparse keyword retrieval."""

    exact_key: str
    scope: str
    normalized_query: str
    raw_query: str
    bm25_score: float
    category: CacheVolatilityTier = CacheVolatilityTier.SEMI_STATIC


class CacheEventRecord(_CacheBaseModel):
    """One lookup/write telemetry event persisted for hit-rate & savings metrics."""

    project_id: UUID
    account_id: UUID
    operation: str
    provider: str | None = None
    tier: CacheHitTier
    hit: bool
    bypass_reason: str | None = None
    category: CacheVolatilityTier | None = None
    lookup_ms: float = Field(default=0.0, ge=0.0)
    model_inference_ms: float = Field(default=0.0, ge=0.0)
    upstream_ms: float | None = Field(default=None, ge=0.0)
    estimated_savings_usd: Decimal = Field(default=Decimal("0"), ge=0)
    query_preview: str | None = None
    observed_at: AwareDatetime


class CacheCleanupResult(_CacheBaseModel):
    """Summary of one cache purge or background cleanup/eviction run."""

    expired_removed: int = Field(default=0, ge=0)
    evicted_removed: int = Field(default=0, ge=0)
    purged_removed: int = Field(default=0, ge=0)
    vector_removed: int = Field(default=0, ge=0)
    freed_bytes: int = Field(default=0, ge=0)
    remaining_entries: int = Field(default=0, ge=0)
    remaining_bytes: int = Field(default=0, ge=0)
    ran_at: AwareDatetime


class CacheEntrySummary(_CacheBaseModel):
    """Safe summary row of one cached entry for UI browsing and pinning."""

    entry_id: str
    kind: str  # "search" | "fetch"
    scope: str
    provider: str
    label: str  # normalized query or canonical URL
    category: CacheVolatilityTier
    sub_category: str | None = None
    pinned: bool
    hit_count: int = Field(ge=0)
    payload_bytes: int = Field(ge=0)
    created_at: AwareDatetime
    expires_at: AwareDatetime
    last_accessed_at: AwareDatetime
    age_seconds: int = Field(ge=0)


class CacheCategoryStats(_CacheBaseModel):
    """Per-volatility-category entry, storage, and hit-rate metrics."""

    category: CacheVolatilityTier
    entries: int = Field(default=0, ge=0)
    pinned_entries: int = Field(default=0, ge=0)
    payload_bytes: int = Field(default=0, ge=0)
    hits: int = Field(default=0, ge=0)
    misses: int = Field(default=0, ge=0)
    hit_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    avg_ttl_seconds: int = Field(default=0, ge=0)


class CacheTimeBucket(_CacheBaseModel):
    """One hourly/daily telemetry bucket for cache hit-rate & savings trends."""

    bucket_start: AwareDatetime
    exact_hits: int = Field(default=0, ge=0)
    semantic_hits: int = Field(default=0, ge=0)
    bm25_hits: int = Field(default=0, ge=0)
    hybrid_hits: int = Field(default=0, ge=0)
    url_hits: int = Field(default=0, ge=0)
    misses: int = Field(default=0, ge=0)
    bypasses: int = Field(default=0, ge=0)
    hit_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    savings_usd: Decimal = Field(default=Decimal("0"), ge=0)


class HotQueryStat(_CacheBaseModel):
    """One frequently reused head query or URL surfaced in metrics."""

    label: str
    kind: str
    provider: str
    category: CacheVolatilityTier
    hit_count: int = Field(ge=0)
    pinned: bool = False
    estimated_savings_usd: Decimal = Field(default=Decimal("0"), ge=0)
    last_accessed_at: AwareDatetime


class CacheMetricsSnapshot(_CacheBaseModel):
    """Comprehensive project or system cache telemetry & intelligence view."""

    window_hours: int = Field(default=24, ge=1)
    total_lookups: int = Field(default=0, ge=0)
    total_hits: int = Field(default=0, ge=0)
    total_misses: int = Field(default=0, ge=0)
    total_bypasses: int = Field(default=0, ge=0)
    hit_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    hits_by_tier: dict[str, int] = Field(default_factory=dict)
    bypasses_by_reason: dict[str, int] = Field(default_factory=dict)
    estimated_savings_usd: Decimal = Field(default=Decimal("0"), ge=0)
    quota_calls_avoided: int = Field(default=0, ge=0)
    avg_hit_latency_ms: float = Field(default=0.0, ge=0.0)
    avg_miss_latency_ms: float = Field(default=0.0, ge=0.0)
    avg_passthrough_ms: float = Field(default=0.0, ge=0.0)
    speedup_factor: float | None = Field(default=None, ge=0.0)
    storage_entries: int = Field(default=0, ge=0)
    storage_bytes: int = Field(default=0, ge=0)
    max_cache_bytes: int = Field(default=536_870_912, ge=0)
    max_entries: int = Field(default=50_000, ge=0)
    head_hit_share: float = Field(default=0.0, ge=0.0, le=1.0)
    one_hit_tail_ratio: float = Field(default=0.0, ge=0.0, le=1.0)
    categories: list[CacheCategoryStats] = Field(default_factory=list)
    timeline: list[CacheTimeBucket] = Field(default_factory=list)
    hot_queries: list[HotQueryStat] = Field(default_factory=list)
    active_backend: CacheBackendKind = CacheBackendKind.SQLITE
    active_retrieval_mode: CacheRetrievalMode = CacheRetrievalMode.EXACT_ONLY
    embedding_fingerprint: str | None = None
    generated_at: AwareDatetime


class ClassificationResult(_CacheBaseModel):
    """Structured volatility classification from heuristic or SystemOne endpoint."""

    category: CacheVolatilityTier
    sub_category: str
    recommended_ttl_seconds: int = Field(ge=0)
    confidence: float = Field(ge=0.0, le=1.0)
    source: ClassifierBackendKind
    reason: str
    cacheable: bool = True


_METADATA_HOSTS: Final[frozenset[str]] = frozenset(
    {
        "169.254.169.254",
        "metadata.google.internal",
        "metadata.goog",
        "instance-data",
        "fd00:ec2::254",
    }
)


def _parse_ip_literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        try:
            return ipaddress.IPv4Address(socket.inet_aton(host))
        except OSError:
            return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def validate_cache_endpoint_url(value: str | None) -> str | None:
    """Validate an admin-configured cache service URL against SSRF to cloud metadata.

    Allows ``http`` / ``https`` endpoints on localhost, Docker service hostnames,
    RFC1918 LAN hosts, and public hosts while rejecting non-HTTP schemes,
    missing hosts, invalid ports, query strings/fragments, link-local addresses
    (``169.254.0.0/16``, ``fe80::/10``, including decimal/hex/shorthand IPv4 and
    IPv4-mapped IPv6 literals), and cloud metadata endpoints (AWS/GCP/Azure IMDS).
    """

    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    try:
        parsed = urlsplit(cleaned)
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("cache endpoint URL is invalid") from exc
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError("cache endpoint URL must use http or https scheme")
    if parsed.query or parsed.fragment:
        raise ValueError("cache endpoint URL must not include a query string or fragment")
    host = (parsed.hostname or "").strip().strip("[]").rstrip(".").lower()
    if not host:
        raise ValueError("cache endpoint URL must include a hostname")
    if host in _METADATA_HOSTS:
        raise ValueError("cloud metadata hosts are not allowed for cache endpoints")
    addr = _parse_ip_literal(host)
    if addr is None:
        return cleaned
    if addr.is_link_local or addr == ipaddress.ip_address("fd00:ec2::254") or addr.is_unspecified:
        raise ValueError("link-local and metadata IP addresses are not allowed for cache endpoints")
    return cleaned


def compute_age_seconds(cached_at: datetime, now: datetime) -> int:
    """Return non-negative whole-second age of a cached timestamp."""

    delta = int((now - cached_at).total_seconds())
    return max(0, delta)


__all__ = [
    "CACHE_SCOPE_CONSTRAINT_ORDER",
    "CacheBackendKind",
    "CacheCategoryStats",
    "CacheCleanupResult",
    "CacheEntrySummary",
    "CacheEventRecord",
    "CacheHitTier",
    "CacheMetricsSnapshot",
    "CachePolicyDecision",
    "CacheRetrievalMode",
    "CacheScope",
    "CacheTimeBucket",
    "CacheVolatilityTier",
    "ClassificationResult",
    "ClassifierBackendKind",
    "DocumentCacheEntry",
    "EffectiveCachePolicy",
    "EmbeddingBackendKind",
    "ExactCacheEntry",
    "HotQueryStat",
    "ItemCacheInfo",
    "RerankBackendKind",
    "ResponseCacheInfo",
    "SemanticMatch",
    "SemanticPointer",
    "SparseMatch",
    "compute_age_seconds",
    "validate_cache_endpoint_url",
]
