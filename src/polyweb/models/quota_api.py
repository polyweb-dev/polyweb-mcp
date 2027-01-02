"""USD transport contracts. The persisted ledger retains its exact credit units."""

from datetime import datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from pydantic import Field, computed_field, model_validator

from polyweb.models import provider_limits as ledger
from polyweb.models.budget_period import BudgetPeriod
from polyweb.models.contracts import ContractModel, UnitKind
from polyweb.models.credentials import CredentialAuthMode

USD_PRICE_VERSION = "usd-v1"


_RENAMED_KEYS: dict[str, str] = {"crd_views": "usd_views", "crd_split_note": "balance_split_note"}


def _crd_to_usd(amount: Any) -> Decimal | None:
    """Return a ledger CRD amount in decimal USD, keeping an unknown amount unknown."""
    return None if amount is None else Decimal(str(amount)) * ledger.CRD_USD_REFERENCE


def _usd_key(key: str) -> str:
    """Return the USD transport name of a CRD-denominated ledger key."""
    if key == "normalized_crd":
        return "spend_usd"
    if key == "crd_debit":
        return "debit_usd"
    return key[:-4] + "_usd"


def _project_usd_item(key: str, item: Any, value: dict[Any, Any]) -> tuple[str, Any] | None:
    """Return the projected ``(name, value)`` of one ledger entry, or ``None`` to drop it."""
    if key in ("period_start", "period_end") and "search_granted_crd" in value:
        return None
    if key == "reference_usd_per_crd":
        return None
    if key == "price_version" and item == ledger.CRD_PRICE_VERSION:
        return key, USD_PRICE_VERSION
    if key.endswith("_crd") or key == "crd_debit":
        return _usd_key(key), _crd_to_usd(item)
    return _RENAMED_KEYS.get(key, key), project_usd(item)


def project_usd(value: Any) -> Any:
    """Project ledger money into decimal USD without changing stored values."""
    if isinstance(value, ContractModel):
        value = value.model_dump()
    if isinstance(value, list):
        return [project_usd(item) for item in value]
    if not isinstance(value, dict):
        return value
    result: dict[str, Any] = {}
    for raw_key, item in value.items():
        projected = _project_usd_item(str(raw_key), item, value)
        if projected is not None:
            name, amount = projected
            result[name] = amount
    if value.get("source") == "operator_grant" and "remaining_crd" in value:
        result["native_unit"] = "USD"
        for native_name in ("native_remaining", "native_allowance"):
            result[native_name] = _crd_to_usd(value.get(native_name))
    return result


class USDContract(ContractModel):
    """Accept an internal contract only at this explicit transport boundary."""

    @model_validator(mode="before")
    @classmethod
    def from_ledger(cls, value: Any) -> Any:
        return project_usd(value)


_VENDOR_CONFIDENCE = frozenset({ledger.Confidence.AUTHORITATIVE, ledger.Confidence.OBSERVED})


_MANUAL_RECORD_SOURCE = "manual_anchor"


class _VendorConfirmed(USDContract):
    """Mark a balance as vendor-confirmed or estimated (TASK-000070).

    The mark reads the confidence, not the source: a local estimate that
    lowered a vendor balance keeps the vendor source but an estimated
    confidence. An operator manual record is an estimate by construction:
    its source (or the pool's manual-record flag) makes the mark false,
    whatever confidence it carries. The mark is computed on every read, and
    an input value is ignored.
    """

    @model_validator(mode="before")
    @classmethod
    def _drop_vendor_confirmed(cls, value: Any) -> Any:
        if isinstance(value, dict) and "vendor_confirmed" in value:
            return {key: item for key, item in value.items() if key != "vendor_confirmed"}
        return value

    @computed_field
    @property
    def vendor_confirmed(self) -> bool:
        """Whether a vendor stated this balance, rather than an estimate or an operator."""

        return (
            # Pydantic supplies typed fields through dynamic attribute access.
            getattr(self, "confidence", None) in _VENDOR_CONFIDENCE  # ty: ignore[unsound-return]
            and getattr(self, "source", None) != _MANUAL_RECORD_SOURCE
            and not getattr(self, "manual_anchor", False)
        )


class USDPriceProfile(USDContract):
    native_usd_per_unit: ledger.OptionalExactDecimal = Field(default=None, ge=0)
    cost_basis: Literal["priced_native_use"] = "priced_native_use"
    price_version: str = USD_PRICE_VERSION
    source: str = "documented"
    estimated: bool = False


class USDTierBalance(_VendorConfirmed):
    pool_id: str
    tier: Literal["free", "paid", "unknown"]
    native_unit: UnitKind
    native_remaining: ledger.OptionalExactDecimal = None
    native_allowance: ledger.OptionalExactDecimal = None
    remaining_usd: ledger.OptionalExactDecimal = None
    allowance_usd: ledger.OptionalExactDecimal = None
    reset_rule: ledger.ResetRule = ledger.ResetRule.UNKNOWN
    reset_at: datetime | None = None
    funding_mode: ledger.FundingMode = ledger.FundingMode.RECURRING
    source: str = "vendor_api"
    confidence: ledger.Confidence = ledger.Confidence.UNKNOWN
    transport_available: bool = True
    label: str | None = None


class USDNativePool(_VendorConfirmed):
    pool_id: str
    provider: str
    auth_mode: ledger.AuthMode
    native_unit: UnitKind
    remaining: ledger.OptionalExactDecimal = None
    allowance: ledger.OptionalExactDecimal = None
    actual_spend_usd: ledger.OptionalExactDecimal = None
    source: str = "vendor_api"
    confidence: ledger.Confidence = ledger.Confidence.UNKNOWN
    reset_at: datetime | None = None
    observed_at: datetime | None = None
    version: int = Field(default=1, ge=1)
    credential_generation: int = 0
    next_sync_at: datetime | None = None
    stale: bool = False
    manual_anchor: bool = False
    tiers: list[USDTierBalance] = Field(default_factory=list)
    tier_split_known: bool = True


class USDVaultKeyAllocation(USDContract):
    project_id: UUID
    project_name: str
    pool_label: str
    budget_limit_usd: ledger.OptionalExactDecimal = None
    budget_used_usd: ledger.ExactDecimal = Decimal("0")
    budget_remaining_usd: ledger.OptionalExactDecimal = None
    budget_period: BudgetPeriod | None = None
    rate_limit: int | None = None
    rate_window_seconds: int = 60


class USDVaultKeyUsage(USDContract):
    key_id: UUID
    label: str
    auth_mode: CredentialAuthMode = CredentialAuthMode.API_KEY
    oauth_connected: bool | None = None
    balance: USDNativePool | None = None
    team_pool_id: UUID | None = None
    team_pool_label: str | None = None
    key_status: ledger.VaultKeyStatus = "active"
    allocations: list[USDVaultKeyAllocation] = Field(default_factory=list)


class USDLimitRecord(USDContract):
    provider: str
    operation: ledger.LimitOperation
    auth_mode: ledger.AuthMode
    supported: bool
    transport_available: bool
    rate: ledger.RateBlock | None = None
    budget: ledger.BudgetBlock | None = None
    native_unit: UnitKind | None = None
    native_pool_id: str | None = None
    conversion_profile: USDPriceProfile = Field(default_factory=USDPriceProfile)
    plan_name: str | None = None
    usage_url: str | None = None
    version: int = Field(default=1, ge=1)


class USDView(USDContract):
    state: Literal["finite", "unmetered", "unavailable", "unknown"]
    operation: ledger.LimitOperation
    remaining_usd: ledger.OptionalExactDecimal = None
    local_remaining_usd: ledger.OptionalExactDecimal = None
    request_cost_usd: ledger.OptionalExactDecimal = None
    shared_pool_id: str | None = None
    possible_standard_calls: ledger.OptionalExactDecimal = None
    price_version: str | None = None
    priced: bool = True


class USDUsageTotal(USDContract):
    provider: str
    operation: ledger.LimitOperation
    spend_usd: ledger.ExactDecimal = Decimal("0")
    attempt_count: int = 0
    volume_count: int = 0


class USDAuditEvent(USDContract):
    event_id: str
    provider: str
    auth_mode: ledger.AuthMode
    operation: ledger.LimitOperation | None = None
    pool_id: str | None = None
    observed_at: datetime
    source: str
    reason: str
    old_native: ledger.OptionalExactDecimal = None
    new_native: ledger.OptionalExactDecimal = None
    old_usd: ledger.OptionalExactDecimal = None
    new_usd: ledger.OptionalExactDecimal = None
    debit_usd: ledger.OptionalExactDecimal = None
    native_debit: ledger.OptionalExactDecimal = None
    actual_usd: ledger.OptionalExactDecimal = None
    confidence: ledger.Confidence = ledger.Confidence.OBSERVED
    local_attempt_id: str | None = None
    detail: dict[str, Any] = Field(default_factory=dict)


class USDHistoryPage(USDContract):
    events: list[USDAuditEvent] = Field(default_factory=list)
    next_cursor: str | None = None


class USDGrantsSummary(USDContract):
    provider: str
    auth_mode: ledger.AuthMode
    period: BudgetPeriod = "month"
    version: int = 1
    search_granted_usd: ledger.ExactDecimal = Decimal("0")
    search_consumed_usd: ledger.ExactDecimal = Decimal("0")
    search_reserved_usd: ledger.ExactDecimal = Decimal("0")
    fetch_granted_usd: ledger.ExactDecimal = Decimal("0")
    fetch_consumed_usd: ledger.ExactDecimal = Decimal("0")
    fetch_reserved_usd: ledger.ExactDecimal = Decimal("0")


class USDLimitDetail(_VendorConfirmed):
    plan_name: str | None = None
    native_unit: UnitKind | None = None
    native_balance: ledger.OptionalExactDecimal = None
    native_allowance: ledger.OptionalExactDecimal = None
    usd_per_call: ledger.OptionalExactDecimal = None
    actual_spend_usd: ledger.OptionalExactDecimal = None
    reset_at: datetime | None = None
    reset_rule: ledger.ResetRule = ledger.ResetRule.UNKNOWN
    usage_url: str | None = None
    source: str = "vendor_api"
    confidence: ledger.Confidence = ledger.Confidence.UNKNOWN
    last_sync_at: datetime | None = None
    stale: bool = False
    price_version: str = USD_PRICE_VERSION
    balance_split_note: str | None = None
    rate_windows: list[ledger.RateWindow] = Field(default_factory=list)
    retry_after_seconds: int | None = Field(default=None, ge=0)
    tier_split_known: bool = True
    aggregate_pool_id: str | None = None


class USDAuthLimits(USDContract):
    auth_mode: ledger.AuthMode
    transport_available: bool = False
    search: USDLimitRecord | None = None
    fetch: USDLimitRecord | None = None
    free_tiers: list[USDTierBalance] = Field(default_factory=list)
    paid_tiers: list[USDTierBalance] = Field(default_factory=list)
    unknown_tiers: list[USDTierBalance] = Field(default_factory=list)
    tier_split_known: bool = True
    aggregate_pool: USDNativePool | None = None
    usd_views: list[USDView] = Field(default_factory=list)
    rate_progress: list[ledger.RateProgressView] = Field(default_factory=list)
    grants: USDGrantsSummary | None = None
    detail: USDLimitDetail | None = None


class USDProviderLimits(USDContract):
    provider: str
    active_auth_mode: ledger.AuthMode
    auths: list[USDAuthLimits] = Field(default_factory=list)
    documented_keyless_operations: list[ledger.LimitOperation] = Field(default_factory=list)
    version: int = 1
    generated_at: datetime


class USDBudgetPayload(ContractModel):
    """Provider-wide search and fetch ceilings in decimal USD."""

    version: int = Field(default=0, ge=0)
    period: BudgetPeriod = "month"
    search_usd: ledger.ExactDecimal = Decimal("0")
    fetch_usd: ledger.ExactDecimal = Decimal("0")

    def to_ledger(self) -> ledger.CRDGrantPayload:
        """Convert USD to the existing persisted credit unit once on write."""
        return ledger.CRDGrantPayload(
            version=self.version,
            period=self.period,
            search_crd=self.search_usd / ledger.CRD_USD_REFERENCE,
            fetch_crd=self.fetch_usd / ledger.CRD_USD_REFERENCE,
        )
