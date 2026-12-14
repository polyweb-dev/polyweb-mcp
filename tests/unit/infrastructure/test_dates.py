"""Unit tests for shared date parsing and monthly billing-period helpers."""

from datetime import UTC, date, datetime, timedelta, timezone

import pytest

from polyweb.infrastructure.dates import (
    monthly_period_bounds,
    monthly_period_start,
    next_monthly_reset,
    parse_http_date,
    parse_iso_datetime,
    parse_published_datetime,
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


@pytest.mark.parametrize(
    ("raw", "reference", "expected"),
    [
        ("2023-09-25T15:00:15Z", None, datetime(2023, 9, 25, 15, 0, 15, tzinfo=UTC)),
        (
            "Wed, 11 Nov 2026 23:13:16 GMT",
            None,
            datetime(2026, 11, 11, 23, 13, 16, tzinfo=UTC),
        ),
        (
            "Wed, 11 Nov 2026 23:13:16 +0200",
            None,
            datetime(2026, 11, 11, 23, 13, 16, tzinfo=timezone(timedelta(hours=2))),
        ),
        ("Oct 18, 2020", None, datetime(2020, 10, 18, 0, 0, tzinfo=UTC)),
        ("Sep 7, 2026", None, datetime(2026, 9, 7, 0, 0, tzinfo=UTC)),
        ("September 7, 2026", None, datetime(2026, 9, 7, 0, 0, tzinfo=UTC)),
        (
            "4 days ago",
            datetime(2026, 11, 19, 9, 53, 23, tzinfo=UTC),
            datetime(2026, 11, 15, 9, 53, 23, tzinfo=UTC),
        ),
        (
            "1 day ago",
            datetime(2026, 11, 19, 9, 53, 23, tzinfo=UTC),
            datetime(2026, 11, 18, 9, 53, 23, tzinfo=UTC),
        ),
        (
            "2 hours ago",
            datetime(2026, 11, 19, 9, 53, 23, tzinfo=UTC),
            datetime(2026, 11, 19, 7, 53, 23, tzinfo=UTC),
        ),
        ("4 days ago", None, None),
        ("Feb 30, 2026", None, None),
        ("999999999999 days ago", datetime(2026, 11, 19, 9, 53, 23, tzinfo=UTC), None),
        ("not-a-date", datetime(2026, 11, 19, 9, 53, 23, tzinfo=UTC), None),
        ("", None, None),
        (None, None, None),
        (123, None, None),
    ],
)
def test_parse_published_datetime_handles_mixed_formats(
    raw: object, reference: datetime | None, expected: datetime | None
) -> None:
    assert parse_published_datetime(raw, reference=reference) == expected


def test_parse_http_date_normalizes_to_utc_and_rejects_invalid() -> None:
    assert parse_http_date("Thu, 19 Nov 2026 09:53:23 GMT") == datetime(
        2026, 11, 19, 9, 53, 23, tzinfo=UTC
    )
    assert parse_http_date("Thu, 19 Nov 2026 11:53:23 +0200") == datetime(
        2026, 11, 19, 9, 53, 23, tzinfo=UTC
    )
    assert parse_http_date("not-a-date") is None
    assert parse_http_date(None) is None
