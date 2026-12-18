"""Pure rollup and timeline-bucket aggregation for windowed project usage."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import NamedTuple

from polyweb.models import usage as um
from polyweb.models.contracts import UnitKind, UsageOperation
from polyweb.persistence.storage import UsageAnalyticsRow

_ZERO = Decimal("0")
_MAX_DENSE_ALL_DAYS = 366


@dataclass
class _Acc:
    calls: int = 0
    cost_usd: Decimal = _ZERO
    provider_credits: Decimal = _ZERO

    def add(self, cost: Decimal, cred: Decimal) -> None:
        self.calls += 1
        self.cost_usd += cost
        self.provider_credits += cred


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
        if populated:
            first, last = min(first, min(populated)), max(last, max(populated))
    else:
        if not populated:
            return []
        first, last = min(populated), max(max(populated), _floor_bucket(end, hourly=False))
        if (last - first).days > _MAX_DENSE_ALL_DAYS:
            return sorted(populated)
    out: list[datetime] = []
    cur = first
    while cur <= last:
        out.append(cur)
        cur += step
    return out


def _op_rollups(ops: dict[UsageOperation, _Acc], tot: _Acc) -> list[um.UsageOperationRollup]:
    rows = [
        um.UsageOperationRollup(
            operation=op,
            calls=a.calls,
            cost_usd=a.cost_usd,
            provider_credits=a.provider_credits,
            share_pct=_share_pct(a.cost_usd, a.calls, tot),
        )
        for op, a in ops.items()
    ]
    return sorted(rows, key=lambda r: (-r.cost_usd, -r.calls, r.operation.value))


def _bucket_model(
    start: datetime, fmt: str, entry: tuple[_Acc, dict[str, _Acc]] | None
) -> um.UsageTimelineBucket:
    if entry is None:
        return um.UsageTimelineBucket(date=start.strftime(fmt), bucket_start=start)
    tot, provs = entry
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


def build_usage_analytics(
    rows: Sequence[UsageAnalyticsRow],
    *,
    window: um.UsageWindow,
    window_start: datetime | None,
    window_end: datetime,
) -> UsageAnalyticsRollups:
    """Aggregate usage rows into summary, provider/operation rollups, and timeline buckets."""

    hourly, total, est, unpriced = window is um.UsageWindow.H24, _Acc(), False, 0
    provs: dict[str, _Acc] = {}
    prov_ops: dict[str, dict[UsageOperation, _Acc]] = {}
    ops: dict[UsageOperation, _Acc] = {}
    buckets: dict[datetime, tuple[_Acc, dict[str, _Acc]]] = {}
    for r in rows:
        priced = (
            r.cost_usd
            if r.cost_usd is not None
            else (r.units if r.unit_kind is UnitKind.USD else None)
        )
        cost = priced if priced is not None else _ZERO
        unpriced += int(priced is None and r.unit_kind is not UnitKind.FREE)
        est = est or (r.cost_usd is not None and r.cost_estimated)
        cred = r.units if r.unit_kind is UnitKind.CREDIT else _ZERO
        total.add(cost, cred)
        provs.setdefault(r.provider, _Acc()).add(cost, cred)
        prov_ops.setdefault(r.provider, {}).setdefault(r.operation, _Acc()).add(cost, cred)
        ops.setdefault(r.operation, _Acc()).add(cost, cred)
        b_tot, b_provs = buckets.setdefault(
            _floor_bucket(r.observed_at, hourly=hourly), (_Acc(), {})
        )
        b_tot.add(cost, cred)
        b_provs.setdefault(r.provider, _Acc()).add(cost, cred)
    summary = um.UsageWindowSummary(
        total_calls=total.calls,
        total_cost_usd=total.cost_usd,
        total_provider_credits=total.provider_credits,
        providers_count=len(provs),
        cost_estimated=est,
        unpriced_calls=unpriced,
    )
    by_provider = sorted(
        (
            um.UsageProviderRollup(
                provider=p,
                calls=a.calls,
                cost_usd=a.cost_usd,
                provider_credits=a.provider_credits,
                share_pct=_share_pct(a.cost_usd, a.calls, total),
                operations=_op_rollups(prov_ops[p], a),
            )
            for p, a in provs.items()
        ),
        key=lambda r: (-r.cost_usd, -r.calls, r.provider),
    )
    fmt = "%Y-%m-%dT%H:%M:%SZ" if hourly else "%Y-%m-%d"
    starts = _bucket_starts(set(buckets), hourly=hourly, start=window_start, end=window_end)
    timeline = [_bucket_model(s, fmt, buckets.get(s)) for s in starts]
    return UsageAnalyticsRollups(summary, by_provider, _op_rollups(ops, total), timeline)
