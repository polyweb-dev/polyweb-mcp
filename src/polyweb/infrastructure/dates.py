"""Shared date parsing and monthly billing-period helpers for provider adapters.

Narrow helper sharing the invalid/non-string → ``None`` policy across adapter
``_parse_published_at`` functions. Naive, offset, and microsecond inputs are
preserved exactly as :meth:`datetime.fromisoformat` returns them; only
unparseable or non-string values become ``None``. Billing-period parsing that
assigns UTC to naive dates (Firecrawl credit snapshots) stays separate.

``month_start`` and ``next_month_start`` give the UTC calendar-month bounds the
monthly-ledger adapters (Brave, Exa, Keenable, Parallel) share.
"""

import calendar
from datetime import UTC, date, datetime
from typing import Any

__all__ = [
    "month_start",
    "monthly_period_bounds",
    "monthly_period_start",
    "next_month_start",
    "next_monthly_reset",
    "parse_iso_datetime",
    "reset_day_from_billing_period",
    "reset_day_from_manual_payload",
    "validate_reset_day",
]


def parse_iso_datetime(value: Any) -> datetime | None:
    """Parse an ISO-8601 string; non-string or unparseable values are ``None``."""
    if not isinstance(value, str):
        return None
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def month_start(value: datetime) -> datetime:
    """Return the first instant of ``value``'s calendar month in UTC."""
    return datetime(value.year, value.month, 1, tzinfo=UTC)


def next_month_start(value: datetime) -> datetime:
    """Return the first instant of the calendar month after ``value`` in UTC."""
    if value.month == 12:
        return datetime(value.year + 1, 1, 1, tzinfo=UTC)
    return datetime(value.year, value.month + 1, 1, tzinfo=UTC)


def validate_reset_day(reset_day: int | None) -> int | None:
    """Validate an optional day-of-month reset anchor (1..31)."""
    if reset_day is None:
        return None
    if isinstance(reset_day, bool) or not isinstance(reset_day, int) or not 1 <= reset_day <= 31:
        raise ValueError("reset_day must be an integer between 1 and 31")
    return reset_day


def _month_anchor(year: int, month: int, day: int) -> datetime:
    return datetime(year, month, min(day, calendar.monthrange(year, month)[1]), tzinfo=UTC)


def reset_day_from_billing_period(billing_start: date, billing_end: date | None = None) -> int:
    """Infer the monthly reset day (1..31) from a billing period, undoing short-month clamping."""
    start_day = billing_start.day
    if billing_end is not None:
        end_of_month = calendar.monthrange(billing_start.year, billing_start.month)[1]
        gap = (billing_end.year - billing_start.year) * 12 + (
            billing_end.month - billing_start.month
        )
        if start_day == end_of_month and gap == 1 and billing_end.day > start_day:
            return billing_end.day
    return start_day


def reset_day_from_manual_payload(payload: object) -> int | None:
    """Infer the monthly reset day from a stored manual-quota dict payload, if valid."""
    if not isinstance(payload, dict) or not isinstance(payload.get("billing_start"), str):
        return None
    try:
        start = date.fromisoformat(payload["billing_start"])
        raw_end = payload.get("billing_end")
        end = date.fromisoformat(raw_end) if isinstance(raw_end, str) and raw_end else None
    except ValueError:
        return None
    return reset_day_from_billing_period(start, end)


def monthly_period_bounds(
    value: datetime, *, reset_day: int | None = None
) -> tuple[datetime, datetime]:
    """Return ``(period_start, next_reset)`` in UTC for ``value`` and ``reset_day``."""
    day = validate_reset_day(reset_day)
    utc = value.astimezone(UTC) if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if day is None or day == 1:
        return month_start(utc), next_month_start(utc)
    anchor = _month_anchor(utc.year, utc.month, day)
    delta = 1 if utc >= anchor else -1
    other_total = utc.year * 12 + (utc.month - 1) + delta
    other = _month_anchor(other_total // 12, (other_total % 12) + 1, day)
    return (anchor, other) if delta == 1 else (other, anchor)


def monthly_period_start(value: datetime, *, reset_day: int | None = None) -> datetime:
    """Return the UTC start of ``value``'s monthly billing period."""
    return monthly_period_bounds(value, reset_day=reset_day)[0]


def next_monthly_reset(value: datetime, *, reset_day: int | None = None) -> datetime:
    """Return the next UTC monthly reset instant strictly after ``value``."""
    return monthly_period_bounds(value, reset_day=reset_day)[1]
