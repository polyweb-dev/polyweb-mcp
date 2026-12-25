"""Pure Pydantic contracts for windowed project usage and cache analytics."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Final

from pydantic import AwareDatetime, Field

from polyweb.models.cache import UsageWindow as UsageWindow
from polyweb.models.contracts import ContractModel, UsageOperation

_WINDOW_HOURS: Final[dict[UsageWindow, int | None]] = {
    UsageWindow.H24: 24,
    UsageWindow.D7: 168,
    UsageWindow.D30: 720,
    UsageWindow.D90: 2_160,
    UsageWindow.ALL: None,
}
_HOURS_TO_WINDOW: Final[dict[int, UsageWindow]] = {
    h: w for w, h in _WINDOW_HOURS.items() if h is not None
}
MAX_METRICS_WINDOW_HOURS: Final[int] = 2_160


def usage_window_hours(window: UsageWindow) -> int | None:
    return _WINDOW_HOURS[window]


def usage_window_for_hours(hours: int) -> UsageWindow | None:
    return _HOURS_TO_WINDOW.get(hours)


def resolve_usage_window(window: UsageWindow, now: datetime) -> tuple[datetime | None, datetime]:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    end = now.astimezone(UTC)
    hours = _WINDOW_HOURS[window]
    return (None if hours is None else end - timedelta(hours=hours)), end


class PendingMeteringSummary(ContractModel):
    """Windowed summary of open reserved/pending dispatch settlements awaiting reconciliation."""

    count: int = Field(default=0, ge=0)
    reserved_credits: Decimal = Field(default=Decimal("0"), ge=0)
    reserved_cost_usd: Decimal = Field(default=Decimal("0"), ge=0)


class _UsageCountsBase(ContractModel):
    calls: int = Field(default=0, ge=0)
    cost_usd: Decimal = Field(default=Decimal("0"), ge=0)
    provider_credits: Decimal = Field(default=Decimal("0"), ge=0)


class UsageWindowSummary(ContractModel):
    total_calls: int = Field(default=0, ge=0)
    total_cost_usd: Decimal = Field(default=Decimal("0"), ge=0)
    total_provider_credits: Decimal = Field(default=Decimal("0"), ge=0)
    providers_count: int = Field(default=0, ge=0)
    cost_estimated: bool = False
    unpriced_calls: int = Field(default=0, ge=0)
    zero_credit_calls: int = Field(default=0, ge=0)
    unknown_credit_calls: int = Field(default=0, ge=0)
    retry_count: int = Field(default=0, ge=0)
    pending_metering: PendingMeteringSummary = Field(default_factory=PendingMeteringSummary)


class UsageOperationRollup(_UsageCountsBase):
    operation: UsageOperation
    share_pct: float = Field(default=0.0, ge=0.0, le=100.0)
    cost_estimated: bool = False
    unpriced_calls: int = Field(default=0, ge=0)
    zero_credit_calls: int = Field(default=0, ge=0)
    unknown_credit_calls: int = Field(default=0, ge=0)
    retry_count: int = Field(default=0, ge=0)
    pending_metering: PendingMeteringSummary = Field(default_factory=PendingMeteringSummary)


class UsageProviderRollup(_UsageCountsBase):
    provider: str
    share_pct: float = Field(default=0.0, ge=0.0, le=100.0)
    cost_estimated: bool = False
    unpriced_calls: int = Field(default=0, ge=0)
    zero_credit_calls: int = Field(default=0, ge=0)
    unknown_credit_calls: int = Field(default=0, ge=0)
    retry_count: int = Field(default=0, ge=0)
    pending_metering: PendingMeteringSummary = Field(default_factory=PendingMeteringSummary)
    operations: list[UsageOperationRollup] = Field(default_factory=list)


class UsageBucketProviderBreakdown(_UsageCountsBase):
    """Per-provider contribution inside one timeline bucket."""


class UsageTimelineBucket(_UsageCountsBase):
    date: str
    bucket_start: AwareDatetime
    by_provider: dict[str, UsageBucketProviderBreakdown] = Field(default_factory=dict)
