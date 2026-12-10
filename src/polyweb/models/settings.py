"""Typed settings catalog and revisioned system/project settings contracts (P03).

The catalog is the single source of truth for:

* each field's documented default,
* its inheritance policy (project override or system constrained),
* its static safety bounds, and
* the system-owned safety ceiling that can win after project resolution.

Project overrides use :class:`polyweb.models.projects.ProjectSettingsDocument`.
``None`` always means "no override exists" at storage level. A write request can
still send an explicit ``null`` to remove a stored override; the service records
that as a reset. Values such as ``False``, ``0``, and the empty list are real
overrides and never collapse into inheritance.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Final
from uuid import UUID

from pydantic import ConfigDict, Field, field_validator, model_validator

from polyweb.models.cache import (
    CACHE_SCOPE_CONSTRAINT_ORDER,
    CacheBackendKind,
    CacheRetrievalMode,
    CacheScope,
    ClassifierBackendKind,
    EffectiveCachePolicy,
    EmbeddingBackendKind,
    RerankBackendKind,
    RerankProtocolKind,
)
from polyweb.models.contracts import ContractModel, FallbackPolicy
from polyweb.models.projects import (
    TRACE_DETAIL_CONSTRAINT_ORDER,
    ExecutionSettings,
    ProjectSettingsDocument,
    ProjectTracePolicy,
    RoutingSettings,
    SettingsProvenance,
    SettingsResolution,
    TraceDetailPolicy,
    TraceSettings,
)

#: Namespace of the typed system/project settings document.
SETTINGS_NAMESPACE: Final[str] = "projects"

#: Version of the typed settings schema stored with every document.
SETTINGS_SCHEMA_VERSION: Final[int] = 4


class SettingsFieldKind(StrEnum):
    """Wire kind of one typed settings field."""

    ENUM = "enum"
    INTEGER = "integer"
    NUMBER = "number"
    BOOLEAN = "boolean"
    STRING = "string"
    STRING_LIST = "string_list"


class SettingsFieldPolicy(StrEnum):
    """Documented inheritance policy for one settings field."""

    #: System-owned value; a project can never override it.
    SYSTEM_ONLY = "system_only"
    #: A project may replace the system default.
    PROJECT_OVERRIDE = "project_override"
    #: A project may supply a value, but the system safety ceiling always wins.
    SYSTEM_CONSTRAINED = "system_constrained"


class SettingsFieldSpec(ContractModel):
    """One typed settings field and its resolution rule."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    field_id: str
    section: str
    attribute: str
    policy: SettingsFieldPolicy
    kind: SettingsFieldKind
    default: Any
    minimum: int | float | None = None
    maximum: int | float | None = None
    max_items: int | None = None
    safety_limit_attribute: str | None = None
    constraint_order: tuple[str, ...] | None = None
    description: str = ""


#: Ordered catalog used by storage validation, resolution, and API responses.
SETTINGS_FIELD_CATALOG: Final[tuple[SettingsFieldSpec, ...]] = (
    SettingsFieldSpec(
        field_id="routing.fallback_policy",
        section="routing",
        attribute="fallback_policy",
        policy=SettingsFieldPolicy.PROJECT_OVERRIDE,
        kind=SettingsFieldKind.ENUM,
        default=FallbackPolicy.CHAINED,
        description="Fallback behaviour after a provider attempt fails.",
    ),
    SettingsFieldSpec(
        field_id="routing.max_attempts",
        section="routing",
        attribute="max_attempts",
        policy=SettingsFieldPolicy.PROJECT_OVERRIDE,
        kind=SettingsFieldKind.INTEGER,
        default=3,
        minimum=1,
        maximum=10,
        description="Bounded provider attempts for one logical request.",
    ),
    SettingsFieldSpec(
        field_id="execution.cache_enabled",
        section="execution",
        attribute="cache_enabled",
        policy=SettingsFieldPolicy.PROJECT_OVERRIDE,
        kind=SettingsFieldKind.BOOLEAN,
        default=True,
        description="Whether this project may reuse cached execution results.",
    ),
    SettingsFieldSpec(
        field_id="execution.default_timeout_seconds",
        section="execution",
        attribute="default_timeout_seconds",
        policy=SettingsFieldPolicy.SYSTEM_CONSTRAINED,
        kind=SettingsFieldKind.NUMBER,
        default=30.0,
        minimum=1.0,
        maximum=300.0,
        safety_limit_attribute="max_timeout_seconds",
        description="Local execution timeout, capped by the system safety ceiling.",
    ),
    SettingsFieldSpec(
        field_id="execution.max_fanout_concurrency",
        section="execution",
        attribute="max_fanout_concurrency",
        policy=SettingsFieldPolicy.SYSTEM_CONSTRAINED,
        kind=SettingsFieldKind.INTEGER,
        default=5,
        minimum=1,
        maximum=20,
        safety_limit_attribute="max_fanout_concurrency",
        description="Fan-out concurrency, capped by the system safety ceiling.",
    ),
    SettingsFieldSpec(
        field_id="execution.cache_ttl_seconds",
        section="execution",
        attribute="cache_ttl_seconds",
        policy=SettingsFieldPolicy.PROJECT_OVERRIDE,
        kind=SettingsFieldKind.INTEGER,
        default=300,
        minimum=0,
        maximum=86400,
        description="Default L1 search cache lifetime; zero disables search caching.",
    ),
    SettingsFieldSpec(
        field_id="execution.fetch_cache_ttl_seconds",
        section="execution",
        attribute="fetch_cache_ttl_seconds",
        policy=SettingsFieldPolicy.PROJECT_OVERRIDE,
        kind=SettingsFieldKind.INTEGER,
        default=3600,
        minimum=0,
        maximum=86400,
        description="L3 canonical URL fetch cache lifetime; zero disables fetch caching.",
    ),
    SettingsFieldSpec(
        field_id="execution.cache_scope",
        section="execution",
        attribute="cache_scope",
        policy=SettingsFieldPolicy.SYSTEM_CONSTRAINED,
        kind=SettingsFieldKind.ENUM,
        default=CacheScope.ACCOUNT,
        constraint_order=CACHE_SCOPE_CONSTRAINT_ORDER,
        description=(
            "Cache isolation scope. The system value is the broadest sharing allowed; "
            "a project may choose a stricter scope."
        ),
    ),
    SettingsFieldSpec(
        field_id="execution.cache_semantic_enabled",
        section="execution",
        attribute="cache_semantic_enabled",
        policy=SettingsFieldPolicy.PROJECT_OVERRIDE,
        kind=SettingsFieldKind.BOOLEAN,
        default=False,
        description="Enable opt-in L2 semantic / hybrid search cache lookups.",
    ),
    SettingsFieldSpec(
        field_id="execution.cache_similarity_threshold",
        section="execution",
        attribute="cache_similarity_threshold",
        policy=SettingsFieldPolicy.PROJECT_OVERRIDE,
        kind=SettingsFieldKind.NUMBER,
        default=0.86,
        minimum=0.5,
        maximum=0.99,
        description="Minimum vector similarity score to consider an L2 cache candidate.",
    ),
    SettingsFieldSpec(
        field_id="execution.cache_fast_accept_threshold",
        section="execution",
        attribute="cache_fast_accept_threshold",
        policy=SettingsFieldPolicy.PROJECT_OVERRIDE,
        kind=SettingsFieldKind.NUMBER,
        default=0.96,
        minimum=0.8,
        maximum=1.0,
        description="Similarity score at or above which an L2 match skips rerank verification.",
    ),
    SettingsFieldSpec(
        field_id="execution.cache_rerank_verify",
        section="execution",
        attribute="cache_rerank_verify",
        policy=SettingsFieldPolicy.PROJECT_OVERRIDE,
        kind=SettingsFieldKind.BOOLEAN,
        default=True,
        description="Verify gray-zone L2 semantic cache matches with the configured reranker.",
    ),
    SettingsFieldSpec(
        field_id="execution.cache_rerank_threshold",
        section="execution",
        attribute="cache_rerank_threshold",
        policy=SettingsFieldPolicy.PROJECT_OVERRIDE,
        kind=SettingsFieldKind.NUMBER,
        default=0.90,
        minimum=0.5,
        maximum=0.99,
        description="Minimum symmetric reranker equivalence score required for a gray-zone hit.",
    ),
    SettingsFieldSpec(
        field_id="execution.fanout_rerank_enabled",
        section="execution",
        attribute="fanout_rerank_enabled",
        policy=SettingsFieldPolicy.PROJECT_OVERRIDE,
        kind=SettingsFieldKind.BOOLEAN,
        default=False,
        description="Run post-RRF snippet reranking on multi-provider fanout search results.",
    ),
    SettingsFieldSpec(
        field_id="execution.cache_ttl_dynamic_seconds",
        section="execution",
        attribute="cache_ttl_dynamic_seconds",
        policy=SettingsFieldPolicy.PROJECT_OVERRIDE,
        kind=SettingsFieldKind.INTEGER,
        default=1800,
        minimum=0,
        maximum=86400,
        description="TTL for dynamic queries (news, releases, pricing).",
    ),
    SettingsFieldSpec(
        field_id="execution.cache_ttl_semi_static_seconds",
        section="execution",
        attribute="cache_ttl_semi_static_seconds",
        policy=SettingsFieldPolicy.PROJECT_OVERRIDE,
        kind=SettingsFieldKind.INTEGER,
        default=43200,
        minimum=0,
        maximum=604800,
        description="TTL for semi-static queries (docs, products, companies).",
    ),
    SettingsFieldSpec(
        field_id="execution.cache_ttl_evergreen_seconds",
        section="execution",
        attribute="cache_ttl_evergreen_seconds",
        policy=SettingsFieldPolicy.PROJECT_OVERRIDE,
        kind=SettingsFieldKind.INTEGER,
        default=604800,
        minimum=0,
        maximum=2592000,
        description="TTL for evergreen queries (reference facts, algorithms, RFCs).",
    ),
    SettingsFieldSpec(
        field_id="trace.detail",
        section="trace",
        attribute="detail",
        policy=SettingsFieldPolicy.SYSTEM_CONSTRAINED,
        kind=SettingsFieldKind.ENUM,
        default=TraceDetailPolicy.FULL,
        constraint_order=TRACE_DETAIL_CONSTRAINT_ORDER,
        description=(
            "Payload detail for new traces. Full capture is the default; the "
            "system value is the most permissive detail allowed, and a project "
            "may choose stricter."
        ),
    ),
    SettingsFieldSpec(
        field_id="trace.retention_days",
        section="trace",
        attribute="retention_days",
        policy=SettingsFieldPolicy.SYSTEM_CONSTRAINED,
        kind=SettingsFieldKind.INTEGER,
        default=None,
        minimum=1,
        maximum=365,
        safety_limit_attribute="max_trace_retention_days",
        description="Retention window applied to this project's traces, capped by the system.",
    ),
    SettingsFieldSpec(
        field_id="system.max_timeout_seconds",
        section="safety_limits",
        attribute="max_timeout_seconds",
        policy=SettingsFieldPolicy.SYSTEM_ONLY,
        kind=SettingsFieldKind.NUMBER,
        default=300.0,
        minimum=1.0,
        maximum=300.0,
        description="System ceiling for project execution timeouts; projects cannot override it.",
    ),
    SettingsFieldSpec(
        field_id="system.max_fanout_concurrency",
        section="safety_limits",
        attribute="max_fanout_concurrency",
        policy=SettingsFieldPolicy.SYSTEM_ONLY,
        kind=SettingsFieldKind.INTEGER,
        default=20,
        minimum=1,
        maximum=20,
        description="System ceiling for project fan-out concurrency; projects cannot override it.",
    ),
    SettingsFieldSpec(
        field_id="system.max_trace_retention_days",
        section="safety_limits",
        attribute="max_trace_retention_days",
        policy=SettingsFieldPolicy.SYSTEM_ONLY,
        kind=SettingsFieldKind.INTEGER,
        default=365,
        minimum=1,
        maximum=365,
        description="System ceiling for a project's trace retention window.",
    ),
    SettingsFieldSpec(
        field_id="cache.backend",
        section="cache",
        attribute="backend",
        policy=SettingsFieldPolicy.SYSTEM_ONLY,
        kind=SettingsFieldKind.ENUM,
        default=CacheBackendKind.SQLITE,
        description="Active vector/cache storage backend (sqlite or qdrant).",
    ),
    SettingsFieldSpec(
        field_id="cache.qdrant_url",
        section="cache",
        attribute="qdrant_url",
        policy=SettingsFieldPolicy.SYSTEM_ONLY,
        kind=SettingsFieldKind.STRING,
        default=None,
        description="Qdrant HTTP endpoint URL when cache.backend is qdrant.",
    ),
    SettingsFieldSpec(
        field_id="cache.qdrant_grpc_port",
        section="cache",
        attribute="qdrant_grpc_port",
        policy=SettingsFieldPolicy.SYSTEM_ONLY,
        kind=SettingsFieldKind.INTEGER,
        default=6334,
        minimum=1,
        maximum=65535,
        description="Qdrant gRPC port used when prefer_grpc is enabled.",
    ),
    SettingsFieldSpec(
        field_id="cache.qdrant_prefer_grpc",
        section="cache",
        attribute="qdrant_prefer_grpc",
        policy=SettingsFieldPolicy.SYSTEM_ONLY,
        kind=SettingsFieldKind.BOOLEAN,
        default=True,
        description="Connect to Qdrant over gRPC when qdrant-client is available.",
    ),
    SettingsFieldSpec(
        field_id="cache.qdrant_collection",
        section="cache",
        attribute="qdrant_collection",
        policy=SettingsFieldPolicy.SYSTEM_ONLY,
        kind=SettingsFieldKind.STRING,
        default="polyweb_semantic_cache",
        description="Qdrant collection name storing semantic pointers.",
    ),
    SettingsFieldSpec(
        field_id="cache.qdrant_credential_id",
        section="cache",
        attribute="qdrant_credential_id",
        policy=SettingsFieldPolicy.SYSTEM_ONLY,
        kind=SettingsFieldKind.STRING,
        default=None,
        description="Vault secret slot reference for an external Qdrant API key.",
    ),
    SettingsFieldSpec(
        field_id="cache.retrieval_mode",
        section="cache",
        attribute="retrieval_mode",
        policy=SettingsFieldPolicy.SYSTEM_ONLY,
        kind=SettingsFieldKind.ENUM,
        default=CacheRetrievalMode.HYBRID,
        description="L2 retrieval strategy: exact_only, dense, bm25, or hybrid (RRF).",
    ),
    SettingsFieldSpec(
        field_id="cache.embedding_backend",
        section="cache",
        attribute="embedding_backend",
        policy=SettingsFieldPolicy.SYSTEM_ONLY,
        kind=SettingsFieldKind.ENUM,
        default=EmbeddingBackendKind.NONE,
        description="Embedding backend protocol (none, openai_compat, tei, fastembed).",
    ),
    SettingsFieldSpec(
        field_id="cache.embedding_base_url",
        section="cache",
        attribute="embedding_base_url",
        policy=SettingsFieldPolicy.SYSTEM_ONLY,
        kind=SettingsFieldKind.STRING,
        default=None,
        description="Base URL for the configured HTTP embedding server.",
    ),
    SettingsFieldSpec(
        field_id="cache.embedding_model",
        section="cache",
        attribute="embedding_model",
        policy=SettingsFieldPolicy.SYSTEM_ONLY,
        kind=SettingsFieldKind.STRING,
        default=None,
        description="Model identifier sent to the embedding server.",
    ),
    SettingsFieldSpec(
        field_id="cache.embedding_dimensions",
        section="cache",
        attribute="embedding_dimensions",
        policy=SettingsFieldPolicy.SYSTEM_ONLY,
        kind=SettingsFieldKind.INTEGER,
        default=512,
        minimum=64,
        maximum=4096,
        description="Target embedding vector dimensionality (MRL slice if smaller).",
    ),
    SettingsFieldSpec(
        field_id="cache.embedding_credential_id",
        section="cache",
        attribute="embedding_credential_id",
        policy=SettingsFieldPolicy.SYSTEM_ONLY,
        kind=SettingsFieldKind.STRING,
        default=None,
        description="Vault secret slot reference for the embedding provider API key.",
    ),
    SettingsFieldSpec(
        field_id="cache.rerank_backend",
        section="cache",
        attribute="rerank_backend",
        policy=SettingsFieldPolicy.SYSTEM_ONLY,
        kind=SettingsFieldKind.ENUM,
        default=RerankBackendKind.NONE,
        description="Reranker backend (none, http, local).",
    ),
    SettingsFieldSpec(
        field_id="cache.rerank_protocol",
        section="cache",
        attribute="rerank_protocol",
        policy=SettingsFieldPolicy.SYSTEM_ONLY,
        kind=SettingsFieldKind.ENUM,
        default=RerankProtocolKind.TEI,
        description="HTTP rerank wire protocol (tei, cohere_v2, openai_compat).",
    ),
    SettingsFieldSpec(
        field_id="cache.rerank_base_url",
        section="cache",
        attribute="rerank_base_url",
        policy=SettingsFieldPolicy.SYSTEM_ONLY,
        kind=SettingsFieldKind.STRING,
        default=None,
        description="Base URL for the configured HTTP reranking server.",
    ),
    SettingsFieldSpec(
        field_id="cache.rerank_model",
        section="cache",
        attribute="rerank_model",
        policy=SettingsFieldPolicy.SYSTEM_ONLY,
        kind=SettingsFieldKind.STRING,
        default=None,
        description="Model identifier sent to the reranking server.",
    ),
    SettingsFieldSpec(
        field_id="cache.rerank_credential_id",
        section="cache",
        attribute="rerank_credential_id",
        policy=SettingsFieldPolicy.SYSTEM_ONLY,
        kind=SettingsFieldKind.STRING,
        default=None,
        description="Vault secret slot reference for the rerank provider API key.",
    ),
    SettingsFieldSpec(
        field_id="cache.classifier_backend",
        section="cache",
        attribute="classifier_backend",
        policy=SettingsFieldPolicy.SYSTEM_ONLY,
        kind=SettingsFieldKind.ENUM,
        default=ClassifierBackendKind.HEURISTIC,
        description="Volatility classifier backend (heuristic, systemone_mock, systemone_http).",
    ),
    SettingsFieldSpec(
        field_id="cache.classifier_base_url",
        section="cache",
        attribute="classifier_base_url",
        policy=SettingsFieldPolicy.SYSTEM_ONLY,
        kind=SettingsFieldKind.STRING,
        default=None,
        description="Base URL for an external SystemOne classification endpoint.",
    ),
    SettingsFieldSpec(
        field_id="cache.classifier_model",
        section="cache",
        attribute="classifier_model",
        policy=SettingsFieldPolicy.SYSTEM_ONLY,
        kind=SettingsFieldKind.STRING,
        default=None,
        description="Model identifier sent to the SystemOne classifier.",
    ),
    SettingsFieldSpec(
        field_id="cache.classifier_credential_id",
        section="cache",
        attribute="classifier_credential_id",
        policy=SettingsFieldPolicy.SYSTEM_ONLY,
        kind=SettingsFieldKind.STRING,
        default=None,
        description="Vault secret slot reference for the SystemOne API key.",
    ),
    SettingsFieldSpec(
        field_id="cache.lookup_timeout_ms",
        section="cache",
        attribute="lookup_timeout_ms",
        policy=SettingsFieldPolicy.SYSTEM_ONLY,
        kind=SettingsFieldKind.INTEGER,
        default=500,
        minimum=20,
        maximum=5000,
        description="Fail-open timeout budget for semantic cache lookups in milliseconds.",
    ),
    SettingsFieldSpec(
        field_id="cache.max_cache_bytes",
        section="cache",
        attribute="max_cache_bytes",
        policy=SettingsFieldPolicy.SYSTEM_ONLY,
        kind=SettingsFieldKind.INTEGER,
        default=536_870_912,
        minimum=1_048_576,
        maximum=107_374_182_400,
        description="Maximum stored cache payload bytes before capacity eviction.",
    ),
    SettingsFieldSpec(
        field_id="cache.max_entries",
        section="cache",
        attribute="max_entries",
        policy=SettingsFieldPolicy.SYSTEM_ONLY,
        kind=SettingsFieldKind.INTEGER,
        default=50_000,
        minimum=100,
        maximum=10_000_000,
        description="Maximum cached entries before value-aware eviction runs.",
    ),
    SettingsFieldSpec(
        field_id="cache.cleanup_interval_seconds",
        section="cache",
        attribute="cleanup_interval_seconds",
        policy=SettingsFieldPolicy.SYSTEM_ONLY,
        kind=SettingsFieldKind.INTEGER,
        default=300,
        minimum=10,
        maximum=86400,
        description="Background expired-entry sweep interval in seconds.",
    ),
)

_SETTINGS_FIELDS_BY_ID: Final[dict[str, SettingsFieldSpec]] = {
    spec.field_id: spec for spec in SETTINGS_FIELD_CATALOG
}


def settings_field(field_id: str) -> SettingsFieldSpec:
    """Return one catalog field or raise a caller-facing validation error."""

    spec = _SETTINGS_FIELDS_BY_ID.get(field_id)
    if spec is None:
        raise ValueError(f"unknown settings field {field_id!r}")
    return spec


class SystemRoutingDefaults(ContractModel):
    """Non-null system routing defaults."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    fallback_policy: FallbackPolicy = FallbackPolicy.CHAINED
    max_attempts: int = Field(default=3, ge=1, le=10)


class SystemExecutionDefaults(ContractModel):
    """Non-null system execution defaults."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    cache_enabled: bool = True
    default_timeout_seconds: float = Field(default=30.0, ge=1.0, le=300)
    max_fanout_concurrency: int = Field(default=5, ge=1, le=20)
    cache_ttl_seconds: int = Field(default=300, ge=0, le=86400)
    fetch_cache_ttl_seconds: int = Field(default=3600, ge=0, le=86400)
    cache_scope: CacheScope = CacheScope.ACCOUNT
    cache_semantic_enabled: bool = False
    cache_similarity_threshold: float = Field(default=0.86, ge=0.5, le=0.99)
    cache_fast_accept_threshold: float = Field(default=0.96, ge=0.8, le=1.0)
    cache_rerank_verify: bool = True
    cache_rerank_threshold: float = Field(default=0.90, ge=0.5, le=0.99)
    fanout_rerank_enabled: bool = False
    cache_ttl_dynamic_seconds: int = Field(default=1800, ge=0, le=86400)
    cache_ttl_semi_static_seconds: int = Field(default=43200, ge=0, le=604800)
    cache_ttl_evergreen_seconds: int = Field(default=604800, ge=0, le=2592000)


class SystemCacheDefaults(ContractModel):
    """System-owned caching backend, embedding, rerank, and classifier settings."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    backend: CacheBackendKind = CacheBackendKind.SQLITE
    qdrant_url: str | None = None
    qdrant_grpc_port: int = Field(default=6334, ge=1, le=65535)
    qdrant_prefer_grpc: bool = True
    qdrant_collection: str = Field(default="polyweb_semantic_cache", min_length=1, max_length=128)
    qdrant_credential_id: str | None = None
    retrieval_mode: CacheRetrievalMode = CacheRetrievalMode.HYBRID
    embedding_backend: EmbeddingBackendKind = EmbeddingBackendKind.NONE
    embedding_base_url: str | None = None
    embedding_model: str | None = None
    embedding_dimensions: int = Field(default=512, ge=64, le=4096)
    embedding_credential_id: str | None = None
    rerank_backend: RerankBackendKind = RerankBackendKind.NONE
    rerank_protocol: RerankProtocolKind = RerankProtocolKind.TEI
    rerank_base_url: str | None = None
    rerank_model: str | None = None
    rerank_credential_id: str | None = None
    classifier_backend: ClassifierBackendKind = ClassifierBackendKind.HEURISTIC
    classifier_base_url: str | None = None
    classifier_model: str | None = None
    classifier_credential_id: str | None = None
    lookup_timeout_ms: int = Field(default=500, ge=20, le=5000)
    max_cache_bytes: int = Field(default=536_870_912, ge=1_048_576, le=107_374_182_400)
    max_entries: int = Field(default=50_000, ge=100, le=10_000_000)
    cleanup_interval_seconds: int = Field(default=300, ge=10, le=86400)


class SystemTraceDefaults(ContractModel):
    """System trace defaults; detail is the most permissive allowed value."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    detail: TraceDetailPolicy = TraceDetailPolicy.FULL


class SystemSafetyLimits(ContractModel):
    """System-owned ceilings that win after project override resolution."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    max_timeout_seconds: float = Field(default=300.0, ge=1.0, le=300)
    max_fanout_concurrency: int = Field(default=20, ge=1, le=20)
    max_trace_retention_days: int = Field(default=365, ge=1, le=365)


class SystemSettingsPayload(ContractModel):
    """Validated system defaults plus their safety ceilings."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    routing: SystemRoutingDefaults = Field(default_factory=SystemRoutingDefaults)
    execution: SystemExecutionDefaults = Field(default_factory=SystemExecutionDefaults)
    trace: SystemTraceDefaults = Field(default_factory=SystemTraceDefaults)
    safety_limits: SystemSafetyLimits = Field(default_factory=SystemSafetyLimits)
    cache: SystemCacheDefaults = Field(default_factory=SystemCacheDefaults)

    @model_validator(mode="after")
    def _defaults_fit_safety_limits(self) -> SystemSettingsPayload:
        if self.execution.default_timeout_seconds > self.safety_limits.max_timeout_seconds:
            raise ValueError(
                "system default_timeout_seconds must not exceed safety_limits.max_timeout_seconds"
            )
        if self.execution.max_fanout_concurrency > self.safety_limits.max_fanout_concurrency:
            raise ValueError(
                "system max_fanout_concurrency must not exceed safety_limits.max_fanout_concurrency"
            )
        return self


class SystemSettingsDocument(SystemSettingsPayload):
    """Effective system settings document with its durable revision.

    Revision ``0`` means no system document has been written yet and the
    documented catalog defaults are in force.
    """

    revision: int = Field(default=1, ge=0)


class SystemSettingsUpdate(SystemSettingsPayload):
    """Replacement system settings write with an expected revision."""

    expected_revision: int = Field(ge=0)


class ProjectSettingsUpdate(ContractModel):
    """Bounded project settings write against one expected revision.

    Sections omitted from the request keep their current overrides. An explicit
    ``null`` section resets every override in that section. Within a present
    section, omitted fields keep their current override, an explicit ``null``
    removes one override, and any other value replaces it. Lists replace
    wholesale.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    expected_revision: int = Field(ge=0)
    routing: RoutingSettings | None = None
    execution: ExecutionSettings | None = None
    trace: TraceSettings | None = None

    @model_validator(mode="after")
    def _requires_a_section(self) -> ProjectSettingsUpdate:
        if not ({"routing", "execution", "trace"} & self.model_fields_set):
            raise ValueError("a project settings update must name routing, execution or trace")
        return self


class SettingsCopyMode(StrEnum):
    """How a settings copy treats values the source project inherits."""

    #: Copy only overrides the source project explicitly set. The default.
    OVERRIDES_ONLY = "overrides_only"
    #: Pin the source project's effective values as explicit target overrides.
    EFFECTIVE_SNAPSHOT = "effective_snapshot"


#: Rejection code: the field is installation-owned and can never be copied.
COPY_FIELD_SYSTEM_ONLY: Final[str] = "SYSTEM_ONLY"
#: Rejection code: overrides-only mode found no source override for the field.
COPY_FIELD_NOT_OVERRIDDEN: Final[str] = "NOT_OVERRIDDEN"
#: Rejection code: the source binding names a credential owned by another project.
COPY_CREDENTIAL_PRIVATE: Final[str] = "PRIVATE_CREDENTIAL"
#: Rejection code: the target project has no grant for the system credential.
COPY_CREDENTIAL_NOT_GRANTED: Final[str] = "CREDENTIAL_NOT_GRANTED"
#: Rejection code: the source binding's credential is no longer active.
COPY_CREDENTIAL_UNAVAILABLE: Final[str] = "CREDENTIAL_UNAVAILABLE"
#: Rejection code: the target already uses the same route label for the credential.
COPY_BINDING_ROUTE_CONFLICT: Final[str] = "BINDING_ROUTE_CONFLICT"
#: Rejection code: a binding reference is not available to the target.
COPY_BINDING_UNAVAILABLE: Final[str] = "BINDING_UNAVAILABLE"


class SettingsCopyRequest(ContractModel):
    """One revision-bound settings copy against an explicit source project.

    The three expected revisions are the dry-run binding: a preview returns
    them, and applying that preview must echo exactly those values. Any system,
    source, or target change in between produces a conflict instead of silently
    copying a stale plan.

    Provider binding references are copied only when named explicitly in
    ``binding_versions`` (binding id -> the version the preview showed); an
    omitted or empty mapping copies no binding. A binding changed since the
    preview, or one that is no longer eligible for the target, is a conflict or
    a rejection rather than a silent copy.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    source_project_id: UUID
    expected_source_revision: int = Field(ge=0)
    expected_target_revision: int = Field(ge=0)
    expected_system_revision: int = Field(ge=0)
    mode: SettingsCopyMode = SettingsCopyMode.OVERRIDES_ONLY
    fields: tuple[str, ...] | None = None
    binding_versions: dict[UUID, int] = Field(default_factory=dict)

    @field_validator("fields")
    @classmethod
    def _unique_fields(cls, value: tuple[str, ...] | None) -> tuple[str, ...] | None:
        if value is not None and not value:
            raise ValueError("copy fields must not be empty")
        if value is not None and len(set(value)) != len(value):
            raise ValueError("copy fields must not repeat")
        return value

    @field_validator("binding_versions")
    @classmethod
    def _positive_binding_versions(cls, value: dict[UUID, int]) -> dict[UUID, int]:
        if any(version < 1 for version in value.values()):
            raise ValueError("binding versions must be positive")
        return value


class SettingsCopyField(ContractModel):
    """One field the copy plan writes, with the source value's provenance."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    field_id: str
    section: str
    attribute: str
    provenance: SettingsProvenance
    value: Any
    changed: bool
    constraint_applied: bool = False


class SettingsCopyRejection(ContractModel):
    """One field or binding reference the copy plan refuses to write.

    ``field_id`` is a catalog field id, or ``binding:<binding uuid>`` for an
    ineligible source provider binding reference.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    field_id: str
    reason: str


class SettingsCopyBinding(ContractModel):
    """One source binding reference, its target eligibility, and its selection."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    binding_id: UUID
    credential_id: UUID
    route_label: str
    version: int = Field(ge=1)
    selected: bool
    eligible: bool
    rejection: str | None = None


class SettingsCopyPlan(ContractModel):
    """A dry-run plan: exactly what apply would write plus the visible snapshot.

    ``overrides`` is the planned field-override patch applied to the target;
    fields outside the plan keep the target's existing overrides.
    ``effective_snapshot`` is the explicit effective view the preview showed,
    keyed by catalog field id, so a client never has to recompute inheritance.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    source_project_id: UUID
    target_project_id: UUID
    mode: SettingsCopyMode
    source_revision: int
    target_revision: int
    system_revision: int
    overrides: dict[str, Any]
    effective_snapshot: dict[str, Any]
    fields: list[SettingsCopyField]
    rejected: list[SettingsCopyRejection]
    bindings: list[SettingsCopyBinding]


class SettingsCopyPreview(SettingsCopyPlan):
    """Preview response: the plan plus the target view it would produce."""

    target: SettingsResolution


class SettingsCopyResult(SettingsCopyPlan):
    """Apply response: the applied plan, the new target view, and its audit row.

    ``target_revision`` is the revision of the target after the write (the
    value the target resolution reports). The plan's ``overrides`` are exactly
    what was written.
    """

    target: SettingsResolution
    bindings_copied: list[UUID] = Field(default_factory=list)
    audit_event_id: UUID


def _constrained_enum_value[EnumT: StrEnum](
    system_value: EnumT,
    override: EnumT | None,
    order: tuple[str, ...],
) -> tuple[EnumT, bool]:
    """Return the stricter of the system ceiling and the project override."""

    if override is None:
        return system_value, False
    if order.index(override.value) <= order.index(system_value.value):
        return override, False
    return system_value, True


def resolve_trace_policy(
    *, system: SystemSettingsDocument, project: ProjectSettingsDocument
) -> ProjectTracePolicy:
    """Resolve the trace policy of one project from its validated documents.

    This mirrors the catalog rules for the ``trace`` section so offline paths
    (the span exporter and the retention job) reuse the same defaults, project
    overrides, and system ceilings as the settings API.
    """

    detail, _detail_constrained = _constrained_enum_value(
        system.trace.detail, project.trace.detail, TRACE_DETAIL_CONSTRAINT_ORDER
    )
    retention_days = project.trace.retention_days
    return ProjectTracePolicy(
        detail=TraceDetailPolicy(detail),
        retention_days=(
            min(retention_days, system.safety_limits.max_trace_retention_days)
            if retention_days is not None
            else None
        ),
    )


def _override[T](system_value: T, project_value: T | None) -> T:
    """Return ``project_value`` when explicitly overridden, else ``system_value``."""

    return system_value if project_value is None else project_value


def resolve_cache_policy(
    *, system: SystemSettingsDocument, project: ProjectSettingsDocument
) -> EffectiveCachePolicy:
    """Resolve one project's effective cache policy from validated settings documents."""

    syse = system.execution
    prje = project.execution
    sysc = system.cache
    scope, _constrained = _constrained_enum_value(
        syse.cache_scope, prje.cache_scope, CACHE_SCOPE_CONSTRAINT_ORDER
    )
    return EffectiveCachePolicy(
        cache_enabled=_override(syse.cache_enabled, prje.cache_enabled),
        cache_ttl_seconds=_override(syse.cache_ttl_seconds, prje.cache_ttl_seconds),
        fetch_cache_ttl_seconds=_override(
            syse.fetch_cache_ttl_seconds, prje.fetch_cache_ttl_seconds
        ),
        cache_scope=scope,
        cache_semantic_enabled=_override(syse.cache_semantic_enabled, prje.cache_semantic_enabled),
        cache_similarity_threshold=_override(
            syse.cache_similarity_threshold, prje.cache_similarity_threshold
        ),
        cache_fast_accept_threshold=_override(
            syse.cache_fast_accept_threshold, prje.cache_fast_accept_threshold
        ),
        cache_rerank_verify=_override(syse.cache_rerank_verify, prje.cache_rerank_verify),
        cache_rerank_threshold=_override(syse.cache_rerank_threshold, prje.cache_rerank_threshold),
        fanout_rerank_enabled=_override(syse.fanout_rerank_enabled, prje.fanout_rerank_enabled),
        cache_ttl_dynamic_seconds=_override(
            syse.cache_ttl_dynamic_seconds, prje.cache_ttl_dynamic_seconds
        ),
        cache_ttl_semi_static_seconds=_override(
            syse.cache_ttl_semi_static_seconds, prje.cache_ttl_semi_static_seconds
        ),
        cache_ttl_evergreen_seconds=_override(
            syse.cache_ttl_evergreen_seconds, prje.cache_ttl_evergreen_seconds
        ),
        **sysc.model_dump(),
    )


__all__ = [
    "COPY_BINDING_ROUTE_CONFLICT",
    "COPY_BINDING_UNAVAILABLE",
    "COPY_CREDENTIAL_NOT_GRANTED",
    "COPY_CREDENTIAL_PRIVATE",
    "COPY_CREDENTIAL_UNAVAILABLE",
    "COPY_FIELD_NOT_OVERRIDDEN",
    "COPY_FIELD_SYSTEM_ONLY",
    "SETTINGS_FIELD_CATALOG",
    "SETTINGS_NAMESPACE",
    "SETTINGS_SCHEMA_VERSION",
    "ProjectSettingsUpdate",
    "SettingsCopyBinding",
    "SettingsCopyField",
    "SettingsCopyMode",
    "SettingsCopyPlan",
    "SettingsCopyPreview",
    "SettingsCopyRejection",
    "SettingsCopyRequest",
    "SettingsCopyResult",
    "SettingsFieldKind",
    "SettingsFieldPolicy",
    "SettingsFieldSpec",
    "SystemCacheDefaults",
    "SystemExecutionDefaults",
    "SystemRoutingDefaults",
    "SystemSafetyLimits",
    "SystemSettingsDocument",
    "SystemSettingsPayload",
    "SystemSettingsUpdate",
    "SystemTraceDefaults",
    "resolve_cache_policy",
    "resolve_trace_policy",
    "settings_field",
]
