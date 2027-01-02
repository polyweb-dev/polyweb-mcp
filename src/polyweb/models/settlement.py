"""Pure domain models for dispatch settlement, route suspensions, and ScrapeCreators cost controls.

Lives strictly in the ``models`` layer (imports only stdlib, Pydantic, and
``polyweb.models``). Shared across settings validation, policy enforcement,
atomic persistence, and reconciliation services.
"""

from __future__ import annotations

from decimal import Decimal
from enum import StrEnum
from typing import Final
from uuid import UUID

from pydantic import AwareDatetime, ConfigDict, Field, field_validator, model_validator

from polyweb.models.contracts import ContractModel
from polyweb.models.projects import (
    SCRAPECREATORS_MAX_CREDITS_LOWER,
    SCRAPECREATORS_MAX_CREDITS_UPPER,
    SCRAPECREATORS_MULTI_CREDIT_MIN_CAP,
    SCRAPECREATORS_PAID_TRANSCRIPT_MIN_CAP,
    validate_scrapecreators_execution_controls,
    validate_strict_optional_bool,
    validate_strict_positive_credit_cap,
)
from polyweb.models.provider_limits import AuthMode, LimitOperation


class SettlementState(StrEnum):
    """Durable lifecycle state of one physical upstream dispatch reservation."""

    RESERVED = "reserved"
    PENDING = "pending"
    SETTLED = "settled"
    RELEASED = "released"


class ReconciliationEvidenceKind(StrEnum):
    """Trustworthy evidence sources accepted to resolve a pending charge.

    Untrustworthy heuristics such as result count or current balance alone are
    never valid evidence kinds.
    """

    VENDOR_RECEIPT = "vendor_receipt"
    VENDOR_REFUND_CONFIRMED = "vendor_refund_confirmed"
    OPERATOR_VERIFIED = "operator_verified"


UNTRUSTWORTHY_EVIDENCE_KINDS: Final[frozenset[str]] = frozenset(
    {
        "result_count",
        "balance_snapshot",
        "current_balance",
        "balance_delta",
        "heuristic",
        "estimated",
        "unknown",
    }
)


class ScrapeCreatorsProjectPolicy(ContractModel):
    """Effective per-project ScrapeCreators cost-control policy (fail-closed defaults)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    max_credits_per_call: int = Field(
        default=1,
        ge=SCRAPECREATORS_MAX_CREDITS_LOWER,
        le=SCRAPECREATORS_MAX_CREDITS_UPPER,
    )
    multi_credit_enabled: bool = False
    paid_transcript_enabled: bool = False

    @model_validator(mode="after")
    def _validate_consistency(self) -> ScrapeCreatorsProjectPolicy:
        validate_scrapecreators_execution_controls(
            self.max_credits_per_call,
            self.multi_credit_enabled,
            self.paid_transcript_enabled,
            require_complete=True,
        )
        return self


class ScrapeCreatorsRoutePlan(ContractModel):
    """Resolved ScrapeCreators route and worst-case credit ceiling before vendor I/O."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    route_id: str
    max_credits: int | None = None
    allow_long_transcription: bool = False
    ai_mode: str = "none"
    unpriced_reason: str | None = None

    @property
    def is_multi_credit(self) -> bool:
        return self.max_credits is not None and self.max_credits > 1


class SettlementReconciliationEvidence(ContractModel):
    """Validated trustworthy evidence used to settle or release a pending dispatch."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: ReconciliationEvidenceKind
    actual_credits: int | None = None
    verification_ref: str | None = Field(default=None, max_length=256)
    observed_at: AwareDatetime | None = None
    notes: str | None = Field(default=None, max_length=500)

    @field_validator("actual_credits", mode="before")
    @classmethod
    def _strict_nonneg_credits(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("actual_credits must be a nonnegative integer")
        return value

    @model_validator(mode="after")
    def _validate_by_kind(self) -> SettlementReconciliationEvidence:
        if self.kind is ReconciliationEvidenceKind.VENDOR_REFUND_CONFIRMED:
            if self.actual_credits not in (None, 0):
                raise ValueError("vendor_refund_confirmed evidence requires actual_credits of 0")
            return self
        if self.actual_credits is None:
            raise ValueError(f"{self.kind.value} evidence requires an exact integer actual_credits")
        if self.kind is ReconciliationEvidenceKind.OPERATOR_VERIFIED and not (
            self.verification_ref and self.verification_ref.strip()
        ):
            raise ValueError("operator_verified evidence requires a non-empty verification_ref")
        return self


class DispatchSettlementRecord(ContractModel):
    """Durable settlement record for one physical upstream attempt."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    attempt_id: str
    provider: str
    operation: LimitOperation
    auth_mode: AuthMode
    route_id: str | None = None
    project_id: UUID | None = None
    credential_id: UUID | None = None
    binding_id: UUID | None = None
    upstream_pool_id: UUID | None = None
    native_pool_id: str | None = None
    grant_window_start: str | None = None
    key_pool_id: UUID | None = None
    budget_window_start: str | None = None
    reserved_native: Decimal | None = None
    reserved_crd: Decimal = Decimal("0")
    reserved_micros: int = 0
    sync_generation: int = 0
    state: SettlementState
    actual_native: Decimal | None = None
    actual_crd: Decimal | None = None
    actual_micros: int | None = None
    evidence_source: str | None = None
    reason: str | None = None
    overcharge_detected: bool = False
    created_at: AwareDatetime
    updated_at: AwareDatetime
    settled_at: AwareDatetime | None = None


class SuspendedRouteRecord(ContractModel):
    """Durable route suspension triggered by an observed overcharge."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider: str
    route_id: str
    reason: str
    attempt_id: str | None = None
    reserved_native: Decimal | None = None
    actual_native: Decimal | None = None
    suspended_at: AwareDatetime
    cleared_at: AwareDatetime | None = None
    cleared_by: UUID | None = None

    @property
    def active(self) -> bool:
        return self.cleared_at is None


__all__ = [
    "SCRAPECREATORS_MAX_CREDITS_LOWER",
    "SCRAPECREATORS_MAX_CREDITS_UPPER",
    "SCRAPECREATORS_MULTI_CREDIT_MIN_CAP",
    "SCRAPECREATORS_PAID_TRANSCRIPT_MIN_CAP",
    "UNTRUSTWORTHY_EVIDENCE_KINDS",
    "DispatchSettlementRecord",
    "ReconciliationEvidenceKind",
    "ScrapeCreatorsProjectPolicy",
    "ScrapeCreatorsRoutePlan",
    "SettlementReconciliationEvidence",
    "SettlementState",
    "SuspendedRouteRecord",
    "validate_scrapecreators_execution_controls",
    "validate_strict_optional_bool",
    "validate_strict_positive_credit_cap",
]
