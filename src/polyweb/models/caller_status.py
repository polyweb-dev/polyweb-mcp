"""Caller-facing budget and provider-health response contracts (POLYWEBMCP-85b)."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from polyweb.models.budget_period import BudgetPeriod
from polyweb.models.contracts import BreakerState, ContractModel, UnitKind
from polyweb.models.credentials import CredentialOperation
from polyweb.models.provider_limits import Confidence, OptionalExactDecimal

CallerProviderStatus = Literal[
    "healthy", "degraded", "unavailable", "exhausted", "rate_limited", "unconfigured", "unknown"
]


class ProviderQuotaBalance(ContractModel):
    unit: UnitKind | None = None
    allowance: OptionalExactDecimal = None
    remaining: OptionalExactDecimal = None
    window: str | None = None
    reset_at: datetime | None = None
    confidence: Confidence = Confidence.UNKNOWN
    exhausted: bool = False


class ProviderBudgetEntry(ContractModel):
    provider: str
    binding_id: UUID
    route_label: str
    pool_id: UUID | None = None
    pool_label: str | None = None
    operations: tuple[CredentialOperation, ...] = ()
    cap_usd: OptionalExactDecimal = None
    spent_usd: OptionalExactDecimal = None
    remaining_usd: OptionalExactDecimal = None
    window: BudgetPeriod | None = None
    reset_at: datetime | None = None
    exhausted: bool = False
    provider_quota: ProviderQuotaBalance = ProviderQuotaBalance()


class CallerBudgetResponse(ContractModel):
    project_id: UUID
    generated_at: datetime
    providers: tuple[ProviderBudgetEntry, ...] = ()


class CallerProviderHealthEntry(ContractModel):
    provider: str
    configured: bool = False
    search_enabled: bool = False
    fetch_enabled: bool = False
    status: CallerProviderStatus = "unconfigured"
    routable: bool = False
    reason: str | None = None
    circuit_state: BreakerState = BreakerState.CLOSED
    retry_after_seconds: int | None = None
    reset_at: datetime | None = None
    last_success_at: datetime | None = None
    last_error_at: datetime | None = None


class CallerProviderHealthResponse(ContractModel):
    project_id: UUID
    generated_at: datetime
    providers: tuple[CallerProviderHealthEntry, ...] = ()
