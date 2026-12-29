"""Provider-neutral request, response, usage, and error models."""

from collections.abc import Mapping
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any, Literal, Self
from uuid import UUID

from pydantic import (
    AnyHttpUrl,
    BaseModel,
    ConfigDict,
    Field,
    computed_field,
    field_validator,
    model_serializer,
    model_validator,
)

from polyweb.models.cache import (
    CacheMode,
    ItemCacheInfo,
    ResponseCacheInfo,
    UpstreamCacheObservation,
)
from polyweb.models.provider_access import ALL_BITS
from polyweb.models.provider_names import ProviderName
from polyweb.models.provider_options import FetchProviderOptions, SearchProviderOptions
from polyweb.models.scrapecreators.options import resolve_fetch_route, resolve_search_route
from polyweb.models.scrapecreators.resolver import resolve_search_request_filters
from polyweb.models.scrapecreators.url_matchers import validate_raw_fetch_url


def parse_decimal(value: object, *, allow_negative: bool = False) -> Decimal:
    """Parse a finite, non-negative Decimal without passing through float."""

    if value is None or isinstance(value, (bool, float)):
        raise TypeError("decimal inputs must be finite integers, strings, or Decimals")
    try:
        parsed = value if isinstance(value, Decimal) else Decimal(value)  # ty: ignore[invalid-argument-type]
    except (ArithmeticError, TypeError, ValueError) as exc:
        raise ValueError("value is not a valid Decimal") from exc
    if not parsed.is_finite():
        raise ValueError("Decimal must be finite")
    if not allow_negative and parsed < 0:
        raise ValueError("Decimal must be non-negative")
    return parsed


class ContractModel(BaseModel):
    """Base model used to keep contract payloads strict and serializable."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, populate_by_name=True)


class RoutingMode(StrEnum):
    AUTO = "auto"
    PREFER = "prefer"
    REQUIRE = "require"
    FANOUT = "fanout"


class RoutingPreference(ContractModel):
    """Caller preferences used later by the routing layer.

    ``binding_id`` pins one verified project binding when a project grants
    several credentials of the same provider. It is only a selector: the
    execution layer still proves that the binding belongs to the verified
    project, is enabled for the operation, and resolves a usable credential.
    """

    mode: RoutingMode = RoutingMode.AUTO
    providers: tuple[str, ...] = ()
    allow_fallback: bool = True
    binding_id: UUID | None = None

    @field_validator("providers")
    @classmethod
    def validate_provider_names(cls, providers: tuple[str, ...]) -> tuple[str, ...]:
        if any(not provider.strip() for provider in providers):
            raise ValueError("provider names must not be blank")
        return providers

    @model_validator(mode="after")
    def validate_required_providers(self) -> Self:
        if self.mode is RoutingMode.REQUIRE and not self.providers:
            raise ValueError("routing.providers must not be empty when routing.mode is 'require'")
        return self


_PROJECT_ID_DESCRIPTION = (
    "Project to execute in. Required with a human session. A project API key executes "
    "in its own project; a supplied value must name that project."
)


class SearchRequest(ContractModel):
    project_id: UUID | None = Field(default=None, description=_PROJECT_ID_DESCRIPTION)
    query: str = Field(min_length=1, max_length=2_000)
    limit: int = Field(default=10, ge=1, le=100)
    mode: Literal["turbo", "fast", "basic", "advanced"] | None = None
    extra_bundles: int = Field(default=0, ge=0, le=10_000)
    language: str | None = Field(default=None, min_length=2, max_length=16)
    country_code: str | None = Field(default=None, min_length=2, max_length=2)
    domains: tuple[str, ...] = ()
    routing: RoutingPreference = Field(default_factory=RoutingPreference)
    provider_options: SearchProviderOptions | None = Field(default=None, alias="providerOptions")
    fanout: bool = False
    cache_mode: CacheMode = CacheMode.AUTO
    max_chars_per_result: int | None = Field(
        default=None,
        ge=1,
        le=2_000_000,
        description="Most characters of text (snippet, then metadata text) kept per result.",
    )
    max_chars_total: int | None = Field(
        default=None,
        ge=1,
        le=2_000_000,
        description=(
            "Most characters of text kept across all results; the server ceiling still applies."
        ),
    )

    @model_validator(mode="after")
    def _validate_scrapecreators_search_filters(self) -> Self:
        if self.provider_options is None or self.provider_options.scrapecreators is None:
            return self
        if self.mode is not None:
            raise ValueError("ScrapeCreators Search does not support mode")
        if self.extra_bundles > 0:
            raise ValueError("ScrapeCreators Search does not support extra_bundles")
        if self.domains:
            raise ValueError("ScrapeCreators Search does not support domains filtering")
        sc_opts = self.provider_options.scrapecreators
        descriptor = resolve_search_route(sc_opts)
        if descriptor.query_wire_param == "hashtag" and not self.query.lstrip("#").strip():
            raise ValueError("hashtag query must not be blank")
        resolve_search_request_filters(
            descriptor,
            sc_opts._option_values(),
            country_code=self.country_code,
            language=self.language,
        )
        return self

    @model_serializer(mode="wrap")
    def _serialize_unset_caps(self, handler: Any) -> Any:
        # Unset caps stay off the wire, so queue byte budgets, cache keys and
        # forwarded bodies match requests from before the caps existed.
        payload = handler(self)
        for name in ("max_chars_per_result", "max_chars_total"):
            if getattr(self, name) is None:
                payload.pop(name, None)
        return payload


class SearchResult(ContractModel):
    title: str
    url: AnyHttpUrl
    snippet: str = ""
    published_at: datetime | None = None
    source: str | None = None
    score: float | None = Field(default=None, ge=0, le=1)
    metadata: dict[str, Any] = Field(default_factory=dict)
    sources: list[str] = Field(default_factory=list)
    cache: ItemCacheInfo | None = None

    @model_serializer(mode="wrap")
    def _serialize_optional_cache(self, handler: Any) -> Any:
        payload = handler(self)
        if self.cache is None:
            payload.pop("cache", None)
        return payload


class ProviderTraceItem(ContractModel):
    """Per-provider waterfall row: ``latency_ms`` matches ``polyweb.provider`` span duration;
    ``provider_latency_ms`` is upstream send time only (matching ``polyweb.provider.http``
    and ``usage.latency_ms``). ``cost_credits``/``cost_usd`` stay ``None`` when unknown.
    """

    provider: str
    latency_ms: int = Field(default=0, ge=0)
    provider_latency_ms: int | None = Field(default=None, ge=0)
    status: str = "success"
    results_count: int = Field(default=0, ge=0)
    cost_credits: float | None = Field(default=None, ge=0)
    usage: "UsageEvent | None" = None
    cost_usd: Decimal | None = Field(default=None, ge=0)
    cost_source: "CostSource | None" = None
    error: str | None = None
    billed: bool | None = Field(default=None, exclude=True)

    @property
    def is_billable_attempt(self) -> bool:
        """Return whether this waterfall row succeeded or incurred a confirmed provider charge."""

        return (
            self.status == "success"
            or self.billed is True
            or (self.billed is not False and self.cost_usd is not None and self.cost_usd > 0)
        )

    @field_validator("cost_usd", mode="before")
    @classmethod
    def validate_cost_usd(cls, value: object) -> Decimal | None:
        return None if value is None else parse_decimal(value)


class SearchResponse(ContractModel):
    query: str
    results: list[SearchResult]
    provider: str
    total_results: int | None = Field(default=None, ge=0)
    usage: "UsageEvent | None" = None
    quota_snapshot: "QuotaSnapshot | None" = Field(default=None, exclude=True)
    # Internal marker for a successful response whose vendor omitted metering.
    # It is intentionally excluded from wire serialization for compatibility.
    usage_gap: dict[str, Any] | None = Field(default=None, exclude=True)
    participating_providers: list[str] = Field(default_factory=list)
    waterfall: list[ProviderTraceItem] = Field(default_factory=list)
    provider_metadata: dict[str, Any] | None = None
    cache: ResponseCacheInfo | None = None
    # True when result text was cut to the request's or the server's size caps.
    truncated: bool = False

    @model_serializer(mode="wrap")
    def _serialize_provider_metadata(self, handler: Any) -> Any:
        payload = handler(self)
        if self.provider_metadata is None:
            payload.pop("provider_metadata", None)
        if self.cache is None:
            payload.pop("cache", None)
        if not self.truncated:
            payload.pop("truncated", None)
        return payload


class FetchRequest(ContractModel):
    project_id: UUID | None = Field(default=None, description=_PROJECT_ID_DESCRIPTION)
    url: AnyHttpUrl
    max_chars: int | None = Field(default=None, ge=1, le=2_000_000)
    url_count: int = Field(default=1, ge=1, le=10_000)
    pdf_pages: int = Field(default=0, ge=0, le=10_000)
    json_extract: bool = False
    enhanced: bool = False
    zero_data_retention: bool = False
    routing: RoutingPreference = Field(default_factory=RoutingPreference)
    provider_options: FetchProviderOptions | None = Field(default=None, alias="providerOptions")
    cache_mode: CacheMode = CacheMode.AUTO

    @model_validator(mode="before")
    @classmethod
    def _validate_raw_scrapecreators_url(cls, value: Any) -> Any:
        if not isinstance(value, Mapping):
            return value
        opts = value.get("providerOptions")
        if opts is None:
            opts = value.get("provider_options")
        has_sc = (isinstance(opts, Mapping) and opts.get("scrapecreators") is not None) or (
            isinstance(opts, FetchProviderOptions) and opts.scrapecreators is not None
        )
        raw_url = value.get("url")
        if has_sc and isinstance(raw_url, str):
            validate_raw_fetch_url(raw_url)
        return value

    @model_validator(mode="after")
    def validate_supported_providers(self) -> Self:
        unsupported = list(
            dict.fromkeys(
                provider
                for provider in self.routing.providers
                if provider == ProviderName.BRAVE.value
            )
        )
        if unsupported:
            joined = ", ".join(unsupported)
            raise ValueError(f"provider {joined!r} does not support 'fetch'")
        if self.provider_options is not None and self.provider_options.scrapecreators is not None:
            if self.zero_data_retention:
                raise ValueError("ScrapeCreators does not support zero_data_retention")
            if self.url_count > 1:
                raise ValueError("ScrapeCreators Fetch supports only a single URL per request")
            if self.pdf_pages > 0:
                raise ValueError("ScrapeCreators Fetch does not support pdf_pages")
            if self.json_extract:
                raise ValueError("ScrapeCreators Fetch does not support json_extract")
            if self.enhanced:
                raise ValueError("ScrapeCreators Fetch does not support enhanced extraction")
            resolve_fetch_route(str(self.url), self.provider_options.scrapecreators)
        return self


class FetchedDocument(ContractModel):
    url: AnyHttpUrl
    content: str
    title: str | None = None
    content_type: str | None = None
    fetched_at: datetime
    metadata: dict[str, Any] = Field(default_factory=dict)


class FetchResponse(ContractModel):
    provider: str
    document: FetchedDocument
    usage: "UsageEvent | None" = None
    usage_gap: dict[str, Any] | None = Field(default=None, exclude=True)
    upstream_cache: UpstreamCacheObservation | None = Field(default=None, exclude=True)
    waterfall: list[ProviderTraceItem] = Field(default_factory=list)
    provider_metadata: dict[str, Any] | None = None
    cache: ResponseCacheInfo | None = None

    @model_serializer(mode="wrap")
    def _serialize_provider_metadata(self, handler: Any) -> Any:
        payload = handler(self)
        if self.provider_metadata is None:
            payload.pop("provider_metadata", None)
        if self.cache is None:
            payload.pop("cache", None)
        return payload


class UsageOperation(StrEnum):
    SEARCH = "search"
    FETCH = "fetch"
    COST_ESTIMATE = "cost_estimate"


class UsageStatus(StrEnum):
    """Outcome recorded alongside a usage event's measured latency."""

    SUCCESS = "success"
    FAILURE = "failure"


class UnitKind(StrEnum):
    """Dimension used when aggregating raw usage units."""

    REQUEST = "REQUEST"
    CREDIT = "CREDIT"
    USD = "USD"
    FREE = "FREE"


#: Bookkeeping provider name of the one usage row a fan-out search records.
AGGREGATED_PROVIDER = "aggregated"


class CostSource(StrEnum):
    """Whether a usage event's USD cost was reported by the vendor or estimated."""

    REPORTED = "reported"
    ESTIMATED = "estimated"


class UsageCost(ContractModel):
    """USD cost of one usage event and where that figure came from."""

    model_config = ConfigDict(frozen=True)

    usd: Decimal = Field(ge=0)
    source: CostSource


class UsageEvent(ContractModel):
    provider: str
    operation: UsageOperation
    units: Decimal = Field(ge=0)
    unit_kind: UnitKind | None = None
    display_unit: str | None = None
    cost_usd: Decimal | None = Field(default=None, ge=0)
    cost_source: CostSource | None = None
    observed_at: datetime
    request_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    latency_ms: int | None = Field(default=None, ge=0)
    status: UsageStatus = UsageStatus.SUCCESS

    @field_validator("units", mode="before")
    @classmethod
    def validate_units(cls, value: object) -> Decimal:
        return parse_decimal(value)

    @field_validator("cost_usd", mode="before")
    @classmethod
    def validate_cost_usd(cls, value: object) -> Decimal | None:
        return None if value is None else parse_decimal(value)

    def with_request_context(
        self, rid: str | None = None, ms: int | None = None, *, vendor: bool = True
    ) -> "UsageEvent":
        upd: dict[str, Any] = {}
        if rid is not None and self.request_id != rid:
            if vendor and self.request_id and "vendor_request_id" not in self.metadata:
                upd["metadata"] = {**self.metadata, "vendor_request_id": self.request_id}
            upd["request_id"] = rid
        if ms is not None and self.latency_ms is None:
            upd["latency_ms"] = max(0, ms)
        return self.model_copy(update=upd) if upd else self


class QuotaSource(StrEnum):
    AUTHORITATIVE = "authoritative"
    OBSERVED = "observed"
    ESTIMATED = "estimated"


class QuotaSnapshot(ContractModel):
    provider: str
    source: QuotaSource
    remaining: Decimal | None = Field(default=None, ge=0)
    limit: Decimal | None = Field(default=None, ge=0)
    unit_kind: UnitKind | None = None
    display_unit: str | None = None
    reset_at: datetime | None = None
    observed_at: datetime
    # Local routing state is not a vendor payload and is never serialized.
    metadata: dict[str, Any] = Field(default_factory=dict, exclude=True)

    @computed_field(return_type=Decimal | None)
    @property
    def remaining_percent(self) -> Decimal | None:
        """Return remaining capacity as a canonical 0-100 percentage.

        The percentage is deliberately derived from the native values rather
        than persisted.  A missing/zero limit (or missing remaining value)
        does not describe a bounded allowance, so it remains unknown.  Some
        vendors report promotional balance above their baseline plan; clamp
        that case to 100 while retaining the original native values.
        """

        if self.remaining is None or self.limit is None or self.limit <= 0:
            return None
        ratio = self.remaining / self.limit * Decimal("100")
        return min(Decimal("100"), max(Decimal("0"), ratio))

    @computed_field(return_type=str | None)
    @property
    def window(self) -> str | None:
        """Expose an optional non-sensitive scope label without raw metadata."""

        value = self.metadata.get("window")
        return value if isinstance(value, str) else None

    @model_serializer(mode="wrap")
    def _serialize_compat(self, handler: Any) -> Any:
        """Keep legacy/unknown snapshots backward compatible on the wire.

        The derived percentage is useful only for a canonical unit-bearing
        snapshot.  Omitting it for legacy rows and unknown limits preserves
        the historical payload shape while known quotas gain one consistent
        field.
        """

        payload = handler(self)
        if self.unit_kind is None:
            payload.pop("remaining_percent", None)
        if self.window is None:
            payload.pop("window", None)
        return payload

    @field_validator("remaining", "limit", mode="before")
    @classmethod
    def validate_quota_number(cls, value: object) -> Decimal | None:
        if value is None:
            return None
        return parse_decimal(value)


def is_soft_quota_zero(provider: str, snapshot: QuotaSnapshot) -> bool:
    """Identify non-authoritative zero signals without weakening hard exhaustion."""

    if (
        provider == "keenable"
        and snapshot.source is QuotaSource.OBSERVED
        and snapshot.metadata.get("mode") == "keyless"
        and snapshot.metadata.get("scope") == "shared_pool_local_observation"
    ):
        # This is only this process's view of a shared IP/pool rate limit. A
        # local count reaching zero cannot prove the vendor pool is exhausted;
        # let the provider's 429 response remain the authoritative pressure.
        return True
    if (
        provider == "tavily"
        and snapshot.remaining == Decimal("0")
        and snapshot.metadata.get("paygo_confirmed") is True
    ):
        # Confirmed PAYGO access keeps metered calls running past the free
        # balance, so a zero free-plan balance is not hard exhaustion here.
        return True
    if provider == "parallel" and snapshot.source is QuotaSource.ESTIMATED:
        # Past the $5/month card-on-file credit, Parallel bills the card and
        # never blocks (spend limits only notify), so an estimated $0 is never
        # hard exhaustion; only an observed/authoritative 402 blocks routing.
        return True
    return (
        provider == "exa"
        and snapshot.source is QuotaSource.ESTIMATED
        and (snapshot.metadata.get("soft_zero") is not False)
    )


class CostEstimate(ContractModel):
    provider: str
    operation: UsageOperation
    units: Decimal = Field(ge=0)
    currency: str = "USD"
    notes: str | None = None

    @field_validator("units", mode="before")
    @classmethod
    def validate_units(cls, value: object) -> Decimal:
        return parse_decimal(value)


class ProviderCapabilities(ContractModel):
    search: bool = True
    fetch: bool = False
    cost_estimate: bool = False
    quota: bool = False


class HealthStatus(StrEnum):
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    UNAVAILABLE = "unavailable"
    UNKNOWN = "unknown"


class ProviderHealth(ContractModel):
    provider: str
    status: HealthStatus
    checked_at: datetime
    message: str | None = None


class ProviderError(ContractModel):
    provider: str
    code: str
    message: str
    retryable: bool = False
    status_code: int | None = Field(default=None, ge=100, le=599)
    details: dict[str, Any] = Field(default_factory=dict)


class SecretPresence(StrEnum):
    """Resolved credential presence for a provider."""

    CONFIGURED = "configured"
    MISSING = "missing"
    KEYLESS_PUBLIC = "keyless_public"


class BreakerState(StrEnum):
    """Persisted circuit-breaker state shown on the control surface."""

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitBreakerState(ContractModel):
    """Nested breaker state inside a provider status entry."""

    state: BreakerState = BreakerState.CLOSED
    updated_at: datetime


class CircuitBreakerStatusResponse(ContractModel):
    """Result of a manual circuit-breaker reset."""

    provider: str
    state: BreakerState = BreakerState.CLOSED
    updated_at: datetime


class ProviderPriceRead(ContractModel):
    """Price facts only, without provider state or account metadata."""

    provider_id: str
    call_cost_usd: dict[UsageOperation, Decimal]
    keyless_call_cost_usd: dict[UsageOperation, Decimal]
    free: bool
    keyless: bool


class ProviderStatusResponse(ContractModel):
    """One canonical provider's control-plane status entry.

    ``enable_mask`` and ``support_mask`` are the raw stored masks. ``enabled``
    is the decoded effective global compatibility field.
    """

    provider_id: str
    enabled: bool
    enable_mask: int = Field(ge=0, le=ALL_BITS, strict=True)
    support_mask: int = Field(ge=0, le=ALL_BITS, strict=True)
    call_cost_usd: dict[UsageOperation, Decimal] = Field(default_factory=dict)
    keyless_call_cost_usd: dict[UsageOperation, Decimal] = Field(default_factory=dict)
    health: HealthStatus | None = None
    # When ``health`` was observed; null exactly when ``health`` is null.
    health_checked_at: datetime | None = None
    circuit_breaker: CircuitBreakerState
    latency_p95_ms: int | None = Field(default=None, ge=0)
    secret_presence: SecretPresence
    free_tier_estimates: dict[UsageOperation, Decimal] = Field(default_factory=dict)
    reset_schedule: str | None = None
    # The confirmed, non-secret Tavily key environment, or null for every
    # other provider and when no configuration declares one.
    tavily_key_environment: Literal["dev", "prod"] | None = None


class ProviderTestResponse(ContractModel):
    """Result of a timed provider health probe."""

    provider: str
    ok: bool
    status: HealthStatus
    latency_ms: int = Field(ge=0)
    detail: str | None = None
    checked_at: datetime


class FallbackPolicy(StrEnum):
    """Global routing fallback policy."""

    CHAINED = "chained"
    FIRST_ONLY = "first_only"


class RoutingConfigResponse(ContractModel):
    """Persisted global routing defaults."""

    fallback_policy: FallbackPolicy = FallbackPolicy.CHAINED
    max_attempts: int = Field(default=3, ge=1)

    @model_validator(mode="before")
    @classmethod
    def _discard_legacy_preset(cls, value: Any) -> Any:
        if isinstance(value, dict):
            value = {key: item for key, item in value.items() if key != "cost_optimization_preset"}
        return value


class RoutingConfigUpdate(ContractModel):
    """Partial routing-policy update merged onto the persisted record."""

    fallback_policy: FallbackPolicy | None = None
    max_attempts: int | None = Field(default=None, ge=1)


def manual_quota_remaining(allowance: Decimal, current_usage: Decimal) -> Decimal:
    """Return the remaining allowance, floored at zero with Decimal math."""

    remaining = allowance - current_usage
    return remaining if remaining > 0 else Decimal("0")


def manual_quota_remaining_percent(allowance: Decimal, current_usage: Decimal) -> Decimal | None:
    """Return remaining capacity as 0-100, or None when allowance is unknown."""

    if allowance <= 0:
        return None
    remaining = manual_quota_remaining(allowance, current_usage)
    ratio = remaining / allowance * Decimal("100")
    return min(Decimal("100"), max(Decimal("0"), ratio))


class _ManualQuotaInputBase(ContractModel):
    """Shared billing-anchor input fields and checks.

    Owned jointly by ``ManualQuota`` and ``ManualQuotaUpdate`` (identical
    input shape). ``ManualQuotaResponse`` is intentionally excluded: it
    validates remaining/optional percent and lacks the window validator.
    """

    billing_start: date
    billing_end: date
    allowance: Decimal = Field(ge=0)
    current_usage: Decimal = Field(ge=0)
    note: str | None = Field(default=None, max_length=500)

    @field_validator("allowance", "current_usage", mode="before")
    @classmethod
    def validate_quota_decimal(cls, value: object) -> Decimal:
        try:
            return parse_decimal(value)
        except TypeError as exc:
            raise ValueError(str(exc)) from exc

    @model_validator(mode="after")
    def validate_billing_window(self) -> Self:
        if self.billing_end <= self.billing_start:
            raise ValueError("billing_end must be after billing_start")
        return self


class ManualQuota(_ManualQuotaInputBase):
    """Operator-entered billing anchor shared by the provider control routes.

    The unit is implied by the provider (Brave/Exa/Parallel use USD with
    Brave costing $0.005/request; other providers use REQUEST/CREDIT). Exa also
    treats ``allowance`` as manual starting credits for its local quota ledger.
    """


class ManualQuotaUpdate(_ManualQuotaInputBase):
    """Full billing-anchor input accepted by PUT; same shape as ManualQuota."""


class ManualQuotaResponse(ContractModel):
    """Stored billing anchor plus derived ESTIMATED capacity for the dashboard.

    ``credential_id`` and ``pool_id`` name the key or shared pool the record
    applies to; both are null for a provider-level record.
    """

    provider: str
    billing_start: date
    billing_end: date
    allowance: Decimal = Field(ge=0)
    current_usage: Decimal = Field(ge=0)
    remaining: Decimal = Field(ge=0)
    remaining_percent: Decimal | None = Field(default=None, ge=0, le=100)
    source: QuotaSource = QuotaSource.ESTIMATED
    updated_at: datetime
    note: str | None = Field(default=None, max_length=500)
    credential_id: UUID | None = None
    pool_id: UUID | None = None

    @field_validator("allowance", "current_usage", "remaining", mode="before")
    @classmethod
    def validate_quota_decimal(cls, value: object) -> Decimal:
        try:
            return parse_decimal(value)
        except TypeError as exc:
            raise ValueError(str(exc)) from exc

    @field_validator("remaining_percent", mode="before")
    @classmethod
    def validate_percent(cls, value: object) -> Decimal | None:
        if value is None:
            return None
        try:
            return parse_decimal(value)
        except TypeError as exc:
            raise ValueError(str(exc)) from exc


ProviderTraceItem.model_rebuild()
SearchResponse.model_rebuild()
FetchResponse.model_rebuild()
