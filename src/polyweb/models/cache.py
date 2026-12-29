"""Pure Pydantic contracts for Polyweb's tiered search and fetch caching."""

from __future__ import annotations

import socket
from contextlib import suppress
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from ipaddress import IPv4Address, IPv6Address, IPv6Network, ip_address, ip_network
from typing import Any, Final
from urllib.parse import urlsplit
from uuid import UUID

import idna
import pydantic
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field


class UsageWindow(StrEnum):
    """Time window shared by project usage and cache metrics analytics."""

    H24 = "24h"
    D7 = "7d"
    D30 = "30d"
    D90 = "90d"
    ALL = "all"


class _CacheBaseModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)


class CacheMode(StrEnum):
    AUTO = "auto"
    LIVE = "live"
    CACHED = "cached"


class CacheHitTier(StrEnum):
    EXACT = "exact"
    SEMANTIC = "semantic"
    BM25 = "bm25"
    HYBRID = "hybrid"
    URL = "url"
    UPSTREAM = "upstream"
    MISS = "miss"
    BYPASS = "bypass"


class CacheOrigin(StrEnum):
    LOCAL = "local"
    UPSTREAM = "upstream"


class UpstreamCacheObservation(_CacheBaseModel):
    """Internal upstream shared-cache observation attached by an adapter (never serialized)."""

    cached: bool = False
    cached_at_raw: str | None = None
    cached_at_malformed: bool = False
    credits_charged: int | None = Field(default=None, ge=0)
    estimated_live_credits: int | None = Field(default=None, ge=0)


class CacheScope(StrEnum):
    PROJECT = "project"
    PROJECT_PRIVATE_WRITE = "project_private_write"
    ACCOUNT = "account"


CACHE_SCOPE_CONSTRAINT_ORDER: Final[tuple[str, ...]] = tuple(scope.value for scope in CacheScope)
UNAVAILABLE_COST_TEXT: Final[str] = "unavailable"
_EST_NOTE: Final[str] = "Estimated spend avoided (USD), not invoice reduction."


class CacheVolatilityTier(StrEnum):
    REALTIME = "realtime"
    DYNAMIC = "dynamic"
    SEMI_STATIC = "semi_static"
    EVERGREEN = "evergreen"


class CacheBackendKind(StrEnum):
    SQLITE = "sqlite"
    QDRANT = "qdrant"


class CacheRetrievalMode(StrEnum):
    EXACT_ONLY = "exact_only"
    DENSE = "dense"
    BM25 = "bm25"
    HYBRID = "hybrid"


class EmbeddingBackendKind(StrEnum):
    NONE = "none"
    OPENAI_COMPAT = "openai_compat"
    TEI = "tei"
    FASTEMBED = "fastembed"


class RerankBackendKind(StrEnum):
    NONE = "none"
    TEI = "tei"
    COHERE_V2 = "cohere_v2"
    OPENAI_COMPAT = "openai_compat"


class ClassifierBackendKind(StrEnum):
    HEURISTIC = "heuristic"
    SYSTEMONE_MOCK = "systemone_mock"
    SYSTEMONE_HTTP = "systemone_http"
    GEMINI = "gemini"


class _CacheProvenanceBase(_CacheBaseModel):
    cached: bool
    origin: CacheOrigin | None = None
    cached_at: AwareDatetime | None = None
    age_seconds: int | None = Field(default=None, ge=0)
    category: CacheVolatilityTier | None = None
    similarity: float | None = Field(default=None, ge=0.0, le=1.0)
    matched_query: str | None = None

    @pydantic.model_serializer(mode="wrap")
    def _omit_none(self, handler: Any) -> Any:
        return {key: value for key, value in handler(self).items() if value is not None}


class ItemCacheInfo(_CacheProvenanceBase):
    tier: CacheHitTier | None = None


class ResponseCacheInfo(_CacheProvenanceBase):
    tier: CacheHitTier
    ttl_seconds: int | None = Field(default=None, ge=0)
    cached_item_count: int = Field(default=0, ge=0)
    live_item_count: int = Field(default=0, ge=0)
    estimated_savings_usd: Decimal | None = Field(default=None, ge=0, description=_EST_NOTE)
    bypass_reason: str | None = None
    etag: str | None = None
    model_inference_ms: float | None = Field(default=None, ge=0.0)


class EffectiveCachePolicy(_CacheBaseModel):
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
    scrapecreators_upstream_cache_enabled: bool = False
    scrapecreators_fetch_cache_ttl_seconds: int = Field(default=604_800, ge=0, le=2_592_000)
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
    rerank_vault_slot: str | None = None
    classifier_vault_slot: str | None = None
    vault_revision: int = Field(default=0, ge=0)
    allow_private_endpoints: bool = True
    embedding_timeout_ms: int = Field(default=5000, ge=100, le=60000)
    rerank_timeout_ms: int = Field(default=5000, ge=100, le=60000)
    classifier_timeout_ms: int = Field(default=3000, ge=100, le=60000)
    lookup_timeout_ms: int = Field(default=500, ge=20, le=5000)
    max_cache_bytes: int = Field(default=536_870_912, ge=1_048_576)
    max_entries: int = Field(default=50_000, ge=100)
    cleanup_interval_seconds: int = Field(default=300, ge=10, le=86400)

    @pydantic.field_validator(
        "qdrant_url", "embedding_base_url", "rerank_base_url", "classifier_base_url", mode="before"
    )
    @classmethod
    def _validate_endpoint_urls(cls, value: object) -> object:
        return validate_cache_endpoint_url(value) if isinstance(value, str) else value

    @pydantic.model_validator(mode="after")
    def _validate_threshold_order(self) -> EffectiveCachePolicy:
        validate_threshold_order(self.cache_similarity_threshold, self.cache_fast_accept_threshold)
        return self


class CachePolicyDecision(_CacheBaseModel):
    allow_read: bool
    allow_write: bool
    allow_upstream: bool = True
    cache_mode: CacheMode = CacheMode.AUTO
    bypass_reason: str | None = None
    effective_ttl_seconds: int = Field(default=0, ge=0)
    allow_semantic: bool = False
    category: CacheVolatilityTier = CacheVolatilityTier.SEMI_STATIC
    read_scopes: tuple[str, ...] = ()
    write_scope: str = ""
    caller_max_age_seconds: int | None = Field(default=None, ge=0)


class _CacheEntryMetaBase(_CacheBaseModel):
    scope: str
    provider: str
    payload_bytes: int = Field(ge=0)
    sub_category: str | None = None
    created_at: AwareDatetime
    expires_at: AwareDatetime
    last_accessed_at: AwareDatetime


class _StoredCacheEntryBase(_CacheEntryMetaBase):
    cache_key: str
    project_id: UUID
    account_id: UUID
    payload_json: str
    category: CacheVolatilityTier = CacheVolatilityTier.SEMI_STATIC
    origin: CacheOrigin = CacheOrigin.LOCAL
    pinned: bool = False
    hit_count: int = Field(default=0, ge=0)
    estimated_unit_cost_usd: Decimal | None = Field(default=Decimal("0"), ge=0)


class ExactCacheEntry(_StoredCacheEntryBase):
    operation: str
    normalized_query: str
    raw_query: str
    context_hash: str
    cached_limit: int = Field(ge=1)
    entry_version: int = Field(default=1, ge=1)


class DocumentCacheEntry(_StoredCacheEntryBase):
    canonical_url: str
    extraction_profile_hash: str
    max_chars: int | None = Field(default=None, ge=1)
    etag: str | None = None


class _SemanticQueryRef(_CacheBaseModel):
    exact_key: str
    scope: str
    normalized_query: str
    raw_query: str
    category: CacheVolatilityTier = CacheVolatilityTier.SEMI_STATIC


class SemanticPointer(_SemanticQueryRef):
    entry_id: str
    context_hash: str
    embedding_fingerprint: str
    pinned: bool = False
    entry_version: int = Field(default=1, ge=1)
    created_at_epoch: int = 0
    expires_at_epoch: int


class SemanticMatch(_SemanticQueryRef):
    entry_id: str
    score: float


class SparseMatch(_SemanticQueryRef):
    bm25_score: float


class CacheEventRecord(_CacheBaseModel):
    project_id: UUID
    account_id: UUID
    operation: str
    provider: str | None = None
    tier: CacheHitTier
    hit: bool
    origin: CacheOrigin | None = None
    bypass_reason: str | None = None
    category: CacheVolatilityTier | None = None
    lookup_ms: float = Field(default=0.0, ge=0.0)
    model_inference_ms: float = Field(default=0.0, ge=0.0)
    upstream_ms: float | None = Field(default=None, ge=0.0)
    estimated_savings_usd: Decimal | None = Field(default=Decimal("0"), ge=0)
    query_preview: str | None = None
    observed_at: AwareDatetime


class CacheCleanupResult(_CacheBaseModel):
    expired_removed: int = Field(default=0, ge=0)
    evicted_removed: int = Field(default=0, ge=0)
    purged_removed: int = Field(default=0, ge=0)
    vector_removed: int = Field(default=0, ge=0)
    freed_bytes: int = Field(default=0, ge=0)
    remaining_entries: int = Field(default=0, ge=0)
    remaining_bytes: int = Field(default=0, ge=0)
    ran_at: AwareDatetime


class CacheEntrySummary(_CacheEntryMetaBase):
    entry_id: str
    kind: str
    label: str
    category: CacheVolatilityTier
    origin: CacheOrigin = CacheOrigin.LOCAL
    pinned: bool
    hit_count: int = Field(ge=0)
    age_seconds: int = Field(ge=0)
    cached_limit: int | None = Field(default=None, ge=1)
    max_chars: int | None = Field(default=None, ge=1)


class CacheCategoryStats(_CacheBaseModel):
    category: CacheVolatilityTier
    entries: int = Field(default=0, ge=0)
    pinned_entries: int = Field(default=0, ge=0)
    payload_bytes: int = Field(default=0, ge=0)
    hits: int = Field(default=0, ge=0)
    misses: int = Field(default=0, ge=0)
    hit_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    avg_ttl_seconds: int = Field(default=0, ge=0)


class CacheTimeBucket(_CacheBaseModel):
    bucket_start: AwareDatetime
    exact_hits: int = Field(default=0, ge=0)
    semantic_hits: int = Field(default=0, ge=0)
    bm25_hits: int = Field(default=0, ge=0)
    hybrid_hits: int = Field(default=0, ge=0)
    url_hits: int = Field(default=0, ge=0)
    upstream_hits: int = Field(default=0, ge=0)
    misses: int = Field(default=0, ge=0)
    bypasses: int = Field(default=0, ge=0)
    hit_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    savings_usd: Decimal = Field(default=Decimal("0"), ge=0, description=_EST_NOTE)
    local_savings_usd: Decimal = Field(default=Decimal("0"), ge=0)
    upstream_savings_usd: Decimal = Field(default=Decimal("0"), ge=0)
    unpriced_hits: int = Field(default=0, ge=0, description="Hits with unavailable pricing.")


class HotQueryStat(_CacheBaseModel):
    label: str
    kind: str
    provider: str
    category: CacheVolatilityTier
    hit_count: int = Field(ge=0)
    pinned: bool = False
    estimated_savings_usd: Decimal | None = Field(default=Decimal("0"), ge=0, description=_EST_NOTE)
    last_accessed_at: AwareDatetime


class CacheMetricsSnapshot(_CacheBaseModel):
    window: UsageWindow | None = None
    window_hours: int = Field(default=24, ge=1)
    total_lookups: int = Field(default=0, ge=0)
    total_hits: int = Field(default=0, ge=0)
    total_misses: int = Field(default=0, ge=0)
    total_bypasses: int = Field(default=0, ge=0)
    hit_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    hits_by_tier: dict[str, int] = Field(default_factory=dict)
    local_hits: int = Field(default=0, ge=0)
    upstream_hits: int = Field(default=0, ge=0)
    bypasses_by_reason: dict[str, int] = Field(default_factory=dict)
    estimated_savings_usd: Decimal = Field(default=Decimal("0"), ge=0, description=_EST_NOTE)
    local_savings_usd: Decimal = Field(default=Decimal("0"), ge=0)
    upstream_savings_usd: Decimal = Field(default=Decimal("0"), ge=0)
    unpriced_hits: int = Field(default=0, ge=0, description="Hits with unavailable pricing.")
    quota_calls_avoided: int = Field(default=0, ge=0)
    avg_hit_latency_ms: float = Field(default=0.0, ge=0.0)
    avg_local_hit_latency_ms: float = Field(default=0.0, ge=0.0)
    avg_upstream_hit_latency_ms: float = Field(default=0.0, ge=0.0)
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
    active_scope: CacheScope = CacheScope.ACCOUNT
    embedding_fingerprint: str | None = None
    generated_at: AwareDatetime


class ClassificationResult(_CacheBaseModel):
    category: CacheVolatilityTier
    sub_category: str
    recommended_ttl_seconds: int = Field(ge=0)
    confidence: float = Field(ge=0.0, le=1.0)
    source: ClassifierBackendKind
    reason: str
    cacheable: bool = True


class RemoteClassificationResult(ClassificationResult):
    inference_ms: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)
    cacheable_score: float | None = Field(default=None, ge=0.0, le=1.0, allow_inf_nan=False)
    model: str | None = None


def validate_threshold_order(similarity: float | None, fast_accept: float | None) -> None:
    if similarity is not None and fast_accept is not None and fast_accept < similarity:
        raise ValueError("cache_fast_accept_threshold must be >= cache_similarity_threshold")


_METADATA_HOSTS = "metadata.google.internal metadata.goog instance-data instance-data.ec2.internal"
_METADATA_SUFFIXES: Final = tuple(f".{h}" for h in _METADATA_HOSTS.split())
_BLOCKED_CIDRS = "0.0.0.0/8 100.100.100.200/32 255.255.255.255/32 fd00:ec2::254/128"
_BLOCKED_NETS: Final = tuple(ip_network(c) for c in _BLOCKED_CIDRS.split())
_EMBEDDED_V4_CIDRS = "64:ff9b::/96 64:ff9b:1::/48 ::ffff:0:0:0/96 ::/96"
_EMBEDDED_V4: Final = tuple(IPv6Network(p) for p in _EMBEDDED_V4_CIDRS.split())


def _ipv6_endpoint_ips(addr: IPv6Address) -> tuple[IPv4Address | IPv6Address, ...]:
    if embedded := addr.ipv4_mapped or addr.sixtofour:
        return (embedded,)
    if addr.teredo is not None:
        return (addr, *addr.teredo)
    if not (addr.is_loopback or addr.is_unspecified) and any(addr in n for n in _EMBEDDED_V4):
        return (addr, IPv4Address(int(addr) & 0xFFFFFFFF))
    return (addr,)


def extract_endpoint_ips(host: str) -> tuple[IPv4Address | IPv6Address, ...]:
    """Parse an IPv4/IPv6 literal (including IPv4-mapped/NAT64/Teredo/packed forms)."""
    try:
        addr = ip_address(host)
    except ValueError:
        try:
            return (IPv4Address(socket.inet_aton(host)),)
        except OSError:
            return ()
    return _ipv6_endpoint_ips(addr) if isinstance(addr, IPv6Address) else (addr,)


def check_endpoint_ip(
    addr: IPv4Address | IPv6Address, *, allow_private: bool, label: str = "endpoint"
) -> None:
    """Enforce SSRF IP policy on one resolved or literal IP address."""
    is_special = addr.is_link_local or addr.is_unspecified or addr.is_multicast
    if is_special or any(addr in net for net in _BLOCKED_NETS):
        raise ValueError("link-local, multicast, unspecified, broadcast, or metadata IP blocked")
    if not allow_private and not addr.is_global:
        raise ValueError(
            f"private or non-global IP addresses are not allowed for {label}s "
            "(set POLYWEB_ALLOW_PRIVATE_ENDPOINTS=true to allow local endpoints)"
        )


def check_endpoint_host(host: str, *, allow_private: bool, label: str = "endpoint") -> None:
    """Enforce SSRF host policy on a normalized hostname or IP literal."""
    if f".{host}".endswith(_METADATA_SUFFIXES):
        raise ValueError(f"cloud metadata hosts are not allowed for {label}s")
    if ips := extract_endpoint_ips(host):
        for addr in ips:
            check_endpoint_ip(addr, allow_private=allow_private, label=label)
    elif not allow_private and ("." not in host or f".{host}".endswith(".localhost")):
        raise ValueError(
            f"private or local hosts are not allowed for {label}s "
            "(set POLYWEB_ALLOW_PRIVATE_ENDPOINTS=true to allow local endpoints)"
        )


_extract_endpoint_ips = extract_endpoint_ips
_check_endpoint_ip = check_endpoint_ip
_check_endpoint_host = check_endpoint_host


def _normalize_host(raw_host: str, *, label: str = "endpoint") -> str:
    if not raw_host.isascii():
        try:
            raw_host = idna.encode(raw_host.lower()).decode("ascii")
        except idna.IDNAError as exc:
            raise ValueError(f"{label} URL hostname is invalid") from exc
    host = raw_host.rstrip(".").lower()
    if not host or any(ch.isspace() or ch in "?#\\/@%" for ch in host):
        raise ValueError(f"{label} URL hostname is invalid")
    return host


def _split_and_check_syntax(cleaned: str, *, label: str = "endpoint") -> str:
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError(f"{label} URL must use http or https scheme")
    if "@" in parsed.netloc or "%" in parsed.netloc:
        raise ValueError(f"{label} URL must not include userinfo or percent-encoding")
    if parsed.port == 0 or parsed.netloc.endswith(":"):
        raise ValueError(f"{label} URL port must be between 1 and 65535")
    return _normalize_host((parsed.hostname or "").strip().strip("[]"), label=label)


def validate_cache_endpoint_url(
    value: str | None, *, allow_private: bool = True, endpoint_label: str = "endpoint"
) -> str | None:
    """Validate an outbound service URL against SSRF, IMDS, credential leaks, and URL smuggling."""
    if value is None:
        return None
    if any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F or ch in "\u2028\u2029" for ch in value):
        raise ValueError(f"{endpoint_label} URL must not contain control characters")
    if not (cleaned := value.strip()):
        return None
    if any(ch.isspace() or ch in "?#\\" for ch in cleaned):
        raise ValueError(f"{endpoint_label} URL must not include whitespace, query, or fragment")
    check_endpoint_host(
        _split_and_check_syntax(cleaned, label=endpoint_label),
        allow_private=allow_private,
        label=endpoint_label,
    )
    return cleaned.rstrip("/")


def validate_model_endpoint_url(value: str | None, *, allow_private: bool = True) -> str | None:
    """Validate a model endpoint URL without emitting cache-specific error phrasing."""
    return validate_cache_endpoint_url(
        value, allow_private=allow_private, endpoint_label="model endpoint"
    )


DEFAULT_CLASSIFIER_BASE_URL: Final[str] = "https://openrouter.ai"
DEFAULT_GEMINI_BASE_URL: Final[str] = "https://generativelanguage.googleapis.com/v1beta"
_CLF_URLS: Final[dict[ClassifierBackendKind, str]] = {
    ClassifierBackendKind.SYSTEMONE_HTTP: DEFAULT_CLASSIFIER_BASE_URL,
    ClassifierBackendKind.GEMINI: DEFAULT_GEMINI_BASE_URL,
}
REMOTE_CLASSIFIER_BACKENDS: Final = frozenset(_CLF_URLS)
default_classifier_base_url = _CLF_URLS.get


def cache_endpoint_origin_parts(url: str | None) -> tuple[str, str, int] | None:
    """Return canonical ``(scheme, host, port)`` using IDNA 2008 (``httpx``), else ``None``."""
    try:
        cleaned = validate_cache_endpoint_url(url, allow_private=True)
    except ValueError:
        return None
    if not cleaned:
        return None
    p, host = urlsplit(cleaned), _split_and_check_syntax(cleaned)
    with suppress(ValueError):
        host = str(ip_address(host))
    sch = p.scheme.lower()
    return (sch, host, p.port or (443 if sch == "https" else 80))


def cache_endpoint_origin(url: str | None) -> str | None:
    parts = cache_endpoint_origin_parts(url)
    if parts is None:
        return None
    sch, host, port = parts
    host_fmt = f"[{host}]" if ":" in host else host
    return f"{sch}://{host_fmt}:{port}"


def compute_age_seconds(cached_at: datetime, now: datetime) -> int:
    """Return non-negative whole-second age of a cached timestamp."""
    return max(0, int((now - cached_at).total_seconds()))
