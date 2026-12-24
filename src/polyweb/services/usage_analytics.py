"""Pure rollup and timeline-bucket aggregation for windowed project usage."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import NamedTuple

from polyweb.models import usage as um
from polyweb.models.contracts import UnitKind, UsageOperation
from polyweb.persistence.storage import UsageAnalyticsRow

_ZERO = Decimal("0")
_MAX_DENSE_BUCKETS = 366


@dataclass
class _Acc:
    calls: int = 0
    cost_usd: Decimal = _ZERO
    provider_credits: Decimal = _ZERO
    cost_estimated: bool = False
    unpriced_calls: int = 0
    zero_credit_calls: int = 0
    unknown_credit_calls: int = 0
    retry_count: int = 0
    pending_count: int = 0
    pending_credits: Decimal = _ZERO
    pending_usd: Decimal = _ZERO

    def add(
        self,
        cost: Decimal,
        cred: Decimal,
        *,
        estimated: bool = False,
        unpriced: bool = False,
        zero_credit: bool = False,
        unknown_credit: bool = False,
    ) -> None:
        self.calls += 1
        self.cost_usd += cost
        self.provider_credits += cred
        self.cost_estimated = self.cost_estimated or estimated
        self.unpriced_calls += int(unpriced)
        self.zero_credit_calls += int(zero_credit)
        self.unknown_credit_calls += int(unknown_credit)

    def add_pending(self, pending: um.PendingMeteringSummary) -> None:
        self.pending_count += pending.count
        self.pending_credits += pending.reserved_credits
        self.pending_usd += pending.reserved_cost_usd

    def pending_summary(self) -> um.PendingMeteringSummary:
        return um.PendingMeteringSummary(
            count=self.pending_count,
            reserved_credits=self.pending_credits,
            reserved_cost_usd=self.pending_usd,
        )


class UsageAnalyticsRollups(NamedTuple):
    summary: um.UsageWindowSummary
    by_provider: list[um.UsageProviderRollup]
    by_operation: list[um.UsageOperationRollup]
    daily_buckets: list[um.UsageTimelineBucket]


def _share_pct(cost: Decimal, calls: int, tot: _Acc) -> float:
    if tot.cost_usd > _ZERO:
        raw = float((cost / tot.cost_usd) * Decimal("100"))
    elif tot.calls > 0:
        raw = (calls / tot.calls) * 100.0
    else:
        return 0.0
    return min(100.0, max(0.0, round(raw, 2)))


def _floor_bucket(instant: datetime, *, hourly: bool) -> datetime:
    utc = instant.astimezone(UTC)
    return utc.replace(hour=utc.hour if hourly else 0, minute=0, second=0, microsecond=0)


def _bucket_starts(
    populated: set[datetime], *, hourly: bool, start: datetime | None, end: datetime
) -> list[datetime]:
    step = timedelta(hours=1) if hourly else timedelta(days=1)
    if start is not None:
        first, last = _floor_bucket(start, hourly=hourly), _floor_bucket(end, hourly=hourly)
    elif populated:
        first, last = min(populated), max(max(populated), _floor_bucket(end, hourly=hourly))
    else:
        return []
    span = (last - first) // step
    if span >= _MAX_DENSE_BUCKETS:
        return sorted(b for b in populated if first <= b <= last)
    return [first + step * i for i in range(max(0, span + 1))]


def _op_rollups(ops: dict[UsageOperation, _Acc], tot: _Acc) -> list[um.UsageOperationRollup]:
    return sorted(
        (
            um.UsageOperationRollup(
                operation=op,
                calls=a.calls,
                cost_usd=a.cost_usd,
                provider_credits=a.provider_credits,
                share_pct=_share_pct(a.cost_usd, a.calls, tot),
                cost_estimated=a.cost_estimated,
                unpriced_calls=a.unpriced_calls,
                zero_credit_calls=a.zero_credit_calls,
                unknown_credit_calls=a.unknown_credit_calls,
                retry_count=a.retry_count,
                pending_metering=a.pending_summary(),
            )
            for op, a in ops.items()
        ),
        key=lambda r: (-r.cost_usd, -r.calls, -r.pending_metering.count, r.operation.value),
    )


def _bucket_model(
    start: datetime, fmt: str, entry: tuple[_Acc, dict[str, _Acc]] | None
) -> um.UsageTimelineBucket:
    tot, provs = entry or (_Acc(), {})
    breakdown = {
        p: um.UsageBucketProviderBreakdown(
            calls=a.calls, cost_usd=a.cost_usd, provider_credits=a.provider_credits
        )
        for p, a in sorted(provs.items())
    }
    return um.UsageTimelineBucket(
        date=start.strftime(fmt),
        bucket_start=start,
        calls=tot.calls,
        cost_usd=tot.cost_usd,
        provider_credits=tot.provider_credits,
        by_provider=breakdown,
    )


def _fold_side_metrics(
    *,
    total: _Acc,
    provs: dict[str, _Acc],
    prov_ops: dict[str, dict[UsageOperation, _Acc]],
    ops: dict[UsageOperation, _Acc],
    retry_counts: Mapping[tuple[str, UsageOperation], int] | None,
    pending_metering: Mapping[tuple[str, UsageOperation], um.PendingMeteringSummary] | None,
) -> None:
    for (provider, op), retries in (retry_counts or {}).items():
        if retries <= 0:
            continue
        total.retry_count += retries
        provs.setdefault(provider, _Acc()).retry_count += retries
        prov_ops.setdefault(provider, {}).setdefault(op, _Acc()).retry_count += retries
        ops.setdefault(op, _Acc()).retry_count += retries
    for (provider, op), pending in (pending_metering or {}).items():
        if pending.count <= 0:
            continue
        total.add_pending(pending)
        provs.setdefault(provider, _Acc()).add_pending(pending)
        prov_ops.setdefault(provider, {}).setdefault(op, _Acc()).add_pending(pending)
        ops.setdefault(op, _Acc()).add_pending(pending)


def build_usage_analytics(
    rows: Sequence[UsageAnalyticsRow],
    *,
    window: um.UsageWindow,
    window_start: datetime | None,
    window_end: datetime,
    retry_counts: Mapping[tuple[str, UsageOperation], int] | None = None,
    pending_metering: Mapping[tuple[str, UsageOperation], um.PendingMeteringSummary] | None = None,
) -> UsageAnalyticsRollups:
    """Aggregate usage rows into summary, provider/operation rollups, and timeline buckets."""

    hourly, total = window is um.UsageWindow.H24, _Acc()
    provs: dict[str, _Acc] = {}
    prov_ops: dict[str, dict[UsageOperation, _Acc]] = {}
    ops: dict[UsageOperation, _Acc] = {}
    buckets: dict[datetime, tuple[_Acc, dict[str, _Acc]]] = {}
    for r in rows:
        priced = r.units if r.cost_usd is None and r.unit_kind is UnitKind.USD else r.cost_usd
        cost = priced if priced is not None else _ZERO
        unpriced = priced is None and r.unit_kind is not UnitKind.FREE
        est = r.cost_usd is not None and r.cost_estimated
        cred = _ZERO if r.unknown_credit else (r.units if r.unit_kind is UnitKind.CREDIT else _ZERO)
        flags = {
            "estimated": est,
            "unpriced": unpriced,
            "zero_credit": r.zero_credit,
            "unknown_credit": r.unknown_credit,
        }
        total.add(cost, cred, **flags)
        provs.setdefault(r.provider, _Acc()).add(cost, cred, **flags)
        prov_ops.setdefault(r.provider, {}).setdefault(r.operation, _Acc()).add(cost, cred, **flags)
        ops.setdefault(r.operation, _Acc()).add(cost, cred, **flags)
        b_key = _floor_bucket(r.observed_at, hourly=hourly)
        b_tot, b_provs = buckets.setdefault(b_key, (_Acc(), {}))
        b_tot.add(cost, cred)
        b_provs.setdefault(r.provider, _Acc()).add(cost, cred)
    _fold_side_metrics(
        total=total,
        provs=provs,
        prov_ops=prov_ops,
        ops=ops,
        retry_counts=retry_counts,
        pending_metering=pending_metering,
    )
    summary = um.UsageWindowSummary(
        total_calls=total.calls,
        total_cost_usd=total.cost_usd,
        total_provider_credits=total.provider_credits,
        providers_count=len(provs),
        cost_estimated=total.cost_estimated,
        unpriced_calls=total.unpriced_calls,
        zero_credit_calls=total.zero_credit_calls,
        unknown_credit_calls=total.unknown_credit_calls,
        retry_count=total.retry_count,
        pending_metering=total.pending_summary(),
    )
    by_provider = sorted(
        (
            um.UsageProviderRollup(
                provider=p,
                calls=a.calls,
                cost_usd=a.cost_usd,
                provider_credits=a.provider_credits,
                share_pct=_share_pct(a.cost_usd, a.calls, total),
                cost_estimated=a.cost_estimated,
                unpriced_calls=a.unpriced_calls,
                zero_credit_calls=a.zero_credit_calls,
                unknown_credit_calls=a.unknown_credit_calls,
                retry_count=a.retry_count,
                pending_metering=a.pending_summary(),
                operations=_op_rollups(prov_ops.get(p, {}), a),
            )
            for p, a in provs.items()
        ),
        key=lambda r: (-r.cost_usd, -r.calls, -r.pending_metering.count, r.provider),
    )
    fmt = "%Y-%m-%dT%H:%M:%SZ" if hourly else "%Y-%m-%d"
    starts = _bucket_starts(set(buckets), hourly=hourly, start=window_start, end=window_end)
    timeline = [_bucket_model(s, fmt, buckets.get(s)) for s in starts]
    return UsageAnalyticsRollups(summary, by_provider, _op_rollups(ops, total), timeline)
