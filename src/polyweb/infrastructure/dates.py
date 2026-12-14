"""Shared date parsing and monthly billing-period helpers for provider adapters.

Narrow helpers sharing the invalid/non-string → ``None`` policy across adapter
``_parse_published_at`` functions:

- :func:`parse_iso_datetime` preserves naive, offset, and microsecond ISO-8601
  values exactly as :meth:`datetime.fromisoformat` returns them.
- :func:`parse_http_date` parses RFC 2822 / HTTP-date headers into UTC.
- :func:`parse_published_datetime` extends ISO-8601 parsing with RFC 2822,
  English ``Mon D, YYYY`` dates, and relative ``N <unit> ago`` durations
  resolved against an explicit reference timestamp.

Billing-period parsing that assigns UTC to naive dates (Firecrawl credit
snapshots) stays separate. ``month_start`` and ``next_month_start`` give the
UTC calendar-month bounds the monthly-ledger adapters (Brave, Exa, Keenable,
Parallel) share.
"""

import calendar
import re
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any

__all__ = [
    "month_start",
    "monthly_period_bounds",
    "monthly_period_start",
    "next_month_start",
    "next_monthly_reset",
    "parse_http_date",
    "parse_iso_datetime",
    "parse_published_datetime",
    "reset_day_from_billing_period",
    "reset_day_from_manual_payload",
    "validate_reset_day",
]

_MONTH_NUMBERS: dict[str, int] = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}

_MONTH_DAY_YEAR_RE = re.compile(r"^([A-Za-z]{3,9})\.?\s+(\d{1,2}),\s*(\d{4})$")
_RELATIVE_AGE_RE = re.compile(
    r"^(\d+)\s+(second|minute|hour|day|week)s?\s+ago$",
    re.IGNORECASE,
)
_UNIT_SECONDS: dict[str, int] = {
    "second": 1,
    "minute": 60,
    "hour": 3600,
    "day": 86400,
    "week": 604800,
}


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


def parse_http_date(value: Any) -> datetime | None:
    """Parse an HTTP-date / RFC 2822 header string into UTC, else ``None``."""
    parsed = _parse_rfc2822_datetime(value)
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def parse_published_datetime(value: Any, *, reference: datetime | None = None) -> datetime | None:
    """Parse ISO-8601, RFC 2822, ``Mon D, YYYY``, or relative ``N <unit> ago`` dates.

    Relative dates resolve against ``reference`` (normalized to UTC); without a
    reference timestamp, relative inputs return ``None`` to keep parsing pure.
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    iso = parse_iso_datetime(text)
    if iso is not None:
        return iso
    rfc2822 = _parse_rfc2822_datetime(text)
    if rfc2822 is not None:
        return rfc2822
    month_day = _parse_month_day_year(text)
    if month_day is not None:
        return month_day
    return _parse_relative_datetime(text, reference)


def _parse_rfc2822_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        return parsedate_to_datetime(text)
    except (TypeError, ValueError, OverflowError):
        return None


def _parse_month_day_year(text: str) -> datetime | None:
    match = _MONTH_DAY_YEAR_RE.match(text)
    if match is None:
        return None
    month = _MONTH_NUMBERS.get(match.group(1).lower())
    if month is None:
        return None
    try:
        return datetime(int(match.group(3)), month, int(match.group(2)), tzinfo=UTC)
    except ValueError:
        return None


def _parse_relative_datetime(text: str, reference: datetime | None) -> datetime | None:
    if reference is None:
        return None
    match = _RELATIVE_AGE_RE.match(text)
    if match is None:
        return None
    amount = int(match.group(1))
    unit_seconds = _UNIT_SECONDS[match.group(2).lower()]
    anchor = (
        reference.astimezone(UTC) if reference.tzinfo is not None else reference.replace(tzinfo=UTC)
    )
    try:
        return anchor - timedelta(seconds=amount * unit_seconds)
    except OverflowError:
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
    if billing_end is not None:
        end_of_month = calendar.monthrange(billing_start.year, billing_start.month)[1]
        gap = (billing_end.year - billing_start.year) * 12 + billing_end.month - billing_start.month
        if billing_start.day == end_of_month and gap == 1 and billing_end.day > billing_start.day:
            return billing_end.day
    return billing_start.day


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
