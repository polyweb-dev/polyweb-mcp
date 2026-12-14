"""Unit tests for shared ISO-8601 and monthly billing-period date helpers."""

from datetime import UTC, date, datetime, timedelta

import pytest

from polyweb.infrastructure.dates import (
    monthly_period_bounds,
    monthly_period_start,
    next_monthly_reset,
    parse_iso_datetime,
    reset_day_from_billing_period,
    validate_reset_day,
)


def test_parse_iso_datetime_accepts_z_as_utc() -> None:
    parsed = parse_iso_datetime("2025-01-02T03:04:05Z")
    assert parsed is not None
    assert parsed.utcoffset() == timedelta(0)


def test_parse_iso_datetime_preserves_offset_naive_and_microseconds() -> None:
    offset = parse_iso_datetime("2025-06-07T08:09:10+02:00")
    assert offset is not None
    assert offset.utcoffset() == timedelta(hours=2)

    naive = parse_iso_datetime("2025-06-07T08:09:10")
    assert naive == datetime(2025, 6, 7, 8, 9, 10)
    assert naive is not None and naive.tzinfo is None

    micro = parse_iso_datetime("2025-06-07T08:09:10.123456Z")
    assert micro is not None
    assert micro.microsecond == 123456
    assert micro.tzinfo == UTC


def test_parse_iso_datetime_rejects_invalid_and_non_string() -> None:
    assert parse_iso_datetime("not-a-date") is None
    assert parse_iso_datetime("") is None
    assert parse_iso_datetime(None) is None
    assert parse_iso_datetime(123) is None
    assert parse_iso_datetime(["2025-01-02"]) is None


@pytest.mark.parametrize(
    ("now", "day", "start", "end"),
    [
        (datetime(2026, 3, 20, 12, tzinfo=UTC), None, (2026, 3, 1), (2026, 4, 1)),
        (datetime(2026, 12, 20, 12, tzinfo=UTC), 1, (2026, 12, 1), (2027, 1, 1)),
        (datetime(2026, 3, 10, 12, tzinfo=UTC), 15, (2026, 2, 15), (2026, 3, 15)),
        (datetime(2026, 3, 15, 0, tzinfo=UTC), 15, (2026, 3, 15), (2026, 4, 15)),
        (datetime(2026, 4, 1, 0, tzinfo=UTC), 15, (2026, 3, 15), (2026, 4, 15)),
        (datetime(2026, 12, 20, 0, tzinfo=UTC), 15, (2026, 12, 15), (2027, 1, 15)),
        (datetime(2027, 1, 5, 0, tzinfo=UTC), 15, (2026, 12, 15), (2027, 1, 15)),
        (datetime(2026, 2, 27, 23, 59, tzinfo=UTC), 31, (2026, 1, 31), (2026, 2, 28)),
        (datetime(2026, 2, 28, 0, tzinfo=UTC), 31, (2026, 2, 28), (2026, 3, 31)),
        (datetime(2026, 3, 1, 0, tzinfo=UTC), 31, (2026, 2, 28), (2026, 3, 31)),
        (datetime(2026, 3, 31, 0, tzinfo=UTC), 31, (2026, 3, 31), (2026, 4, 30)),
        (datetime(2026, 4, 30, 0, tzinfo=UTC), 31, (2026, 4, 30), (2026, 5, 31)),
        (datetime(2028, 2, 28, 23, 59, tzinfo=UTC), 31, (2028, 1, 31), (2028, 2, 29)),
        (datetime(2028, 2, 29, 0, tzinfo=UTC), 31, (2028, 2, 29), (2028, 3, 31)),
    ],
)
def test_monthly_period_bounds_org_reset_day_and_clamping(
    now: datetime, day: int | None, start: tuple[int, int, int], end: tuple[int, int, int]
) -> None:
    expected = (datetime(*start, tzinfo=UTC), datetime(*end, tzinfo=UTC))
    assert monthly_period_bounds(now, reset_day=day) == expected
    assert monthly_period_start(now, reset_day=day) == expected[0]
    assert next_monthly_reset(now, reset_day=day) == expected[1]


def test_reset_day_from_billing_period_and_validation() -> None:
    cases = [
        (date(2026, 3, 15), date(2026, 4, 15), 15),
        (date(2026, 1, 31), date(2026, 2, 28), 31),
        (date(2026, 2, 28), date(2026, 3, 31), 31),
        (date(2026, 2, 28), date(2026, 3, 28), 28),
        (date(2026, 4, 30), date(2026, 5, 31), 31),
        (date(2026, 3, 15), None, 15),
    ]
    for start, end, expected in cases:
        assert reset_day_from_billing_period(start, end) == expected
    for bad in (0, -1, 32, True, False):
        with pytest.raises(ValueError):
            validate_reset_day(bad)  # type: ignore[arg-type]
