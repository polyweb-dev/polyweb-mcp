"""Unit tests for windowed usage models and pure rollup/timeline aggregation."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from polyweb.models.contracts import UnitKind, UsageOperation
from polyweb.models.usage import (
    UsageWindow,
    resolve_usage_window,
    usage_window_for_hours,
    usage_window_hours,
)
from polyweb.persistence.storage import UsageAnalyticsRow
from polyweb.services.usage_analytics import build_usage_analytics

NOW = datetime(2026, 12, 18, 12, 30, 0, tzinfo=UTC)


def _row(
    provider: str,
    op: UsageOperation,
    *,
    units: str = "1",
    kind: UnitKind | None = UnitKind.REQUEST,
    cost: str | None = None,
    est: bool = False,
    at: datetime = NOW,
) -> UsageAnalyticsRow:
    return UsageAnalyticsRow(
        provider=provider,
        operation=op,
        units=Decimal(units),
        unit_kind=kind,
        cost_usd=None if cost is None else Decimal(cost),
        cost_estimated=est,
        observed_at=at,
    )


@pytest.mark.parametrize(
    ("window", "hours"),
    [
        (UsageWindow.H24, 24),
        (UsageWindow.D7, 168),
        (UsageWindow.D30, 720),
        (UsageWindow.D90, 2160),
        (UsageWindow.ALL, None),
    ],
)
def test_usage_window_resolution_and_hour_mappings(window: UsageWindow, hours: int | None) -> None:
    start, end = resolve_usage_window(window, NOW)
    assert end == NOW and usage_window_hours(window) == hours
    if hours is None:
        assert start is None
    else:
        assert start == NOW - timedelta(hours=hours)
        assert usage_window_for_hours(hours) is window
    assert usage_window_for_hours(12) is None
    with pytest.raises(ValueError, match="timezone-aware"):
        resolve_usage_window(window, datetime(2026, 12, 18, 12, 30))


def test_build_usage_analytics_rollups_shares_credits_and_free_fallback() -> None:
    rows = [
        _row("exa", UsageOperation.SEARCH, units="0.02", kind=UnitKind.USD, at=NOW),
        _row(
            "tavily",
            UsageOperation.SEARCH,
            units="3",
            kind=UnitKind.CREDIT,
            cost="0.06",
            est=True,
            at=NOW,
        ),
        _row(
            "tavily",
            UsageOperation.FETCH,
            units="2",
            kind=UnitKind.CREDIT,
            cost="0.02",
            at=NOW,
        ),
        _row("jina", UsageOperation.FETCH, units="1", kind=UnitKind.FREE, at=NOW),
        _row("brave", UsageOperation.SEARCH, units="1", kind=UnitKind.REQUEST, at=NOW),
    ]
    res = build_usage_analytics(
        rows, window=UsageWindow.D7, window_start=NOW - timedelta(days=7), window_end=NOW
    )
    assert res.summary.total_calls == 5
    assert res.summary.total_cost_usd == Decimal("0.10")
    assert res.summary.total_provider_credits == Decimal("5")
    assert (
        res.summary.providers_count,
        res.summary.cost_estimated,
        res.summary.unpriced_calls,
    ) == (
        4,
        True,
        1,
    )
    assert [p.provider for p in res.by_provider] == ["tavily", "exa", "brave", "jina"]
    assert res.by_provider[0].share_pct == 80.0 and res.by_provider[1].share_pct == 20.0
    assert [(o.operation, o.calls, o.share_pct) for o in res.by_provider[0].operations] == [
        (UsageOperation.SEARCH, 1, 75.0),
        (UsageOperation.FETCH, 1, 25.0),
    ]
    assert [(o.operation, o.calls, o.share_pct) for o in res.by_operation] == [
        (UsageOperation.SEARCH, 3, 80.0),
        (UsageOperation.FETCH, 2, 20.0),
    ]
    # Free-only usage falls back to call share instead of all zeros.
    free_only = build_usage_analytics(
        [_row("jina", UsageOperation.FETCH, kind=UnitKind.FREE)] * 3
        + [_row("you", UsageOperation.SEARCH, kind=UnitKind.FREE)],
        window=UsageWindow.ALL,
        window_start=None,
        window_end=NOW,
    )
    assert [(p.provider, p.share_pct) for p in free_only.by_provider] == [
        ("jina", 75.0),
        ("you", 25.0),
    ]


def test_build_usage_analytics_buckets_hourly_daily_and_all() -> None:
    h_start, h_end = resolve_usage_window(UsageWindow.H24, NOW)
    h_res = build_usage_analytics(
        [
            _row(
                "exa",
                UsageOperation.SEARCH,
                units="0.01",
                kind=UnitKind.USD,
                at=NOW - timedelta(hours=2),
            ),
            _row(
                "tavily",
                UsageOperation.SEARCH,
                units="2",
                kind=UnitKind.CREDIT,
                cost="0.04",
                at=NOW,
            ),
        ],
        window=UsageWindow.H24,
        window_start=h_start,
        window_end=h_end,
    )
    assert len(h_res.daily_buckets) == 25
    assert h_res.daily_buckets[-1].date == "2026-12-18T12:00:00Z"
    assert h_res.daily_buckets[-1].by_provider["tavily"].provider_credits == Decimal("2")
    assert sum(b.calls for b in h_res.daily_buckets) == h_res.summary.total_calls

    empty_all = build_usage_analytics([], window=UsageWindow.ALL, window_start=None, window_end=NOW)
    assert empty_all.daily_buckets == []

    sparse_all = build_usage_analytics(
        [
            _row("exa", UsageOperation.SEARCH, at=datetime(2024, 1, 1, 5, 0, tzinfo=UTC)),
            _row("exa", UsageOperation.SEARCH, at=NOW),
        ],
        window=UsageWindow.ALL,
        window_start=None,
        window_end=NOW,
    )
    assert [b.date for b in sparse_all.daily_buckets] == ["2024-01-01", "2026-12-18"]

    # Out-of-window rows never expand an explicit window beyond [floor(start), floor(end)].
    oow = build_usage_analytics(
        [
            _row("exa", UsageOperation.SEARCH, at=NOW - timedelta(days=400)),
            _row("exa", UsageOperation.SEARCH, at=NOW),
            _row("exa", UsageOperation.SEARCH, at=NOW + timedelta(days=30)),
        ],
        window=UsageWindow.H24,
        window_start=h_start,
        window_end=h_end,
    )
    assert len(oow.daily_buckets) == 25
    assert oow.daily_buckets[0].date == "2026-12-17T12:00:00Z"
    assert oow.daily_buckets[-1].date == "2026-12-18T12:00:00Z"

    # Defense-in-depth cap falls back to sparse populated buckets on huge explicit spans.
    huge_span = build_usage_analytics(
        [_row("exa", UsageOperation.SEARCH, at=NOW)],
        window=UsageWindow.H24,
        window_start=NOW - timedelta(days=400),
        window_end=NOW,
    )
    assert [b.date for b in huge_span.daily_buckets] == ["2026-12-18T12:00:00Z"]


def test_build_usage_analytics_distinguishes_zero_vs_unknown_credits_retries_and_pending() -> None:
    from polyweb.models.usage import PendingMeteringSummary

    rows = [
        # Confirmed 0-credit ScrapeCreators call (e.g. empty comments).
        UsageAnalyticsRow(
            provider="scrapecreators",
            operation=UsageOperation.FETCH,
            units=Decimal("0"),
            unit_kind=UnitKind.CREDIT,
            cost_usd=Decimal("0"),
            cost_estimated=False,
            observed_at=NOW,
            zero_credit=True,
        ),
        # Pending / unknown credit call (credits=0, cost=None, unknown_credit=True).
        UsageAnalyticsRow(
            provider="scrapecreators",
            operation=UsageOperation.SEARCH,
            units=Decimal("0"),
            unit_kind=UnitKind.CREDIT,
            cost_usd=None,
            cost_estimated=False,
            observed_at=NOW,
            unknown_credit=True,
        ),
        # Confirmed 15-credit multi-credit call after retry.
        UsageAnalyticsRow(
            provider="scrapecreators",
            operation=UsageOperation.FETCH,
            units=Decimal("15"),
            unit_kind=UnitKind.CREDIT,
            cost_usd=Decimal("0.0282"),
            cost_estimated=True,
            observed_at=NOW,
        ),
    ]
    pending = PendingMeteringSummary(
        count=1,
        reserved_credits=Decimal("25"),
        reserved_cost_usd=Decimal("0.047"),
    )
    res = build_usage_analytics(
        rows,
        window=UsageWindow.D7,
        window_start=NOW - timedelta(days=7),
        window_end=NOW,
        retry_counts={("scrapecreators", UsageOperation.FETCH): 2},
        pending_metering={
            ("scrapecreators", UsageOperation.SEARCH): pending,
        },
    )
    assert res.summary.total_calls == 3
    assert res.summary.total_provider_credits == Decimal("15")
    assert res.summary.total_cost_usd == Decimal("0.0282")
    assert res.summary.zero_credit_calls == 1
    assert res.summary.unknown_credit_calls == 1
    assert res.summary.unpriced_calls == 1
    assert res.summary.retry_count == 2
    assert res.summary.pending_metering == pending
    assert res.by_provider[0].zero_credit_calls == 1
    assert res.by_provider[0].unknown_credit_calls == 1
    assert res.by_provider[0].retry_count == 2
    assert res.by_provider[0].pending_metering == pending
    by_op = {row.operation: row for row in res.by_operation}
    assert by_op[UsageOperation.FETCH].zero_credit_calls == 1
    assert by_op[UsageOperation.FETCH].unknown_credit_calls == 0
    assert by_op[UsageOperation.FETCH].retry_count == 2
    assert by_op[UsageOperation.SEARCH].unknown_credit_calls == 1
    assert by_op[UsageOperation.SEARCH].pending_metering == pending
