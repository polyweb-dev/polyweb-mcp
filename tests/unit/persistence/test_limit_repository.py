"""Pure value helpers of the limit repository: no database."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from polyweb.persistence.limit_repository import (
    _attempt_purge_cutoff,
    _child_dispatch_window_seconds,
    _decimal,
    _decode_detail,
    _dispatch_attribution,
    _mark_dispatch,
)
from polyweb.persistence.limit_rows import LimitAdmissionRow, RateAttemptRow

_NOW = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
_DAY = 86_400


@pytest.mark.parametrize("text", ["NaN", "-NaN", "sNaN", "Infinity", "-Infinity", "inf"])
def test_stored_non_finite_decimal_reads_as_absent(text: str) -> None:
    """A12: a legacy event value that is not a finite number is treated as absent."""

    assert _decimal(text) is None


@pytest.mark.parametrize(("text", "value"), [("960", Decimal("960")), ("0.25", Decimal("0.25"))])
def test_stored_exact_decimal_reads_back(text: str, value: Decimal) -> None:
    assert _decimal(text) == value


@pytest.mark.parametrize("text", ["{not json", "[1, 2]", '"text"', ""])
def test_unreadable_event_detail_reads_as_empty(text: str) -> None:
    """A12: a malformed legacy detail payload is absent, never an error."""

    assert _decode_detail(text) == {}


@pytest.mark.parametrize("longest", [None, 0, 1, 60.0, float(_DAY)])
def test_purge_keeps_two_days_when_no_stored_window_beats_the_catalog_day(
    longest: float | None,
) -> None:
    """POLYWEBMCP-30: catalog-only attempts keep the day window plus a one-day margin."""

    assert _attempt_purge_cutoff(_NOW, longest) == _NOW - timedelta(days=2)


@pytest.mark.parametrize(
    ("longest", "retained_seconds"),
    [
        (float(_DAY + 1), 2 * _DAY + 1),
        (30.0 * _DAY, 31 * _DAY),
        (30 * _DAY - 0.25, 31 * _DAY),
    ],
)
def test_purge_keeps_the_longest_stored_window_plus_a_day(
    longest: float, retained_seconds: int
) -> None:
    """POLYWEBMCP-30: a longer strict window extends retention, rounded up to whole seconds."""

    assert _attempt_purge_cutoff(_NOW, longest) == _NOW - timedelta(seconds=retained_seconds)


def _attempt_row(**values: str | None) -> RateAttemptRow:
    defaults = {
        "attempted_at": "2026-03-01T12:00:00+00:00",
        "expires_at": "2026-03-01T13:00:00+00:00",
    }
    return RateAttemptRow(**{**defaults, **values})


@pytest.mark.parametrize(
    ("expires_at", "seconds"),
    [
        ("2026-03-01T13:00:00+00:00", 3600),
        ("2026-03-01T12:00:01.900000+00:00", 1),
        ("2026-03-01T12:00:00+00:00", 1),
        ("2026-03-01T11:00:00+00:00", 1),
        ("not-a-time", 1),
        (None, 1),
    ],
)
def test_child_dispatch_keeps_its_parent_window_of_at_least_one_second(
    expires_at: str | None, seconds: int
) -> None:
    assert _child_dispatch_window_seconds(_attempt_row(expires_at=expires_at)) == seconds


def test_child_dispatch_window_without_a_start_is_one_second() -> None:
    assert _child_dispatch_window_seconds(_attempt_row(attempted_at="")) == 1


def test_child_dispatch_copies_every_attribution_column() -> None:
    values = {
        "project_id": "p",
        "credential_id": "c",
        "binding_id": "b",
        "upstream_pool_id": "u",
        "request_id": "r",
        "actor_type": "human",
        "actor_id": "a",
    }
    assert _dispatch_attribution(_attempt_row(bucket_id="x", **values)) == values


@pytest.mark.parametrize("completed", [True, False])
def test_mark_dispatch_rewrites_only_a_strict_payload(completed: bool) -> None:
    strict = LimitAdmissionRow(rate_reservations_json='{"kind":"strict","lease_seconds":5}')
    _mark_dispatch(strict, completed=completed)
    assert strict.rate_reservations_json == (
        f'{{"dispatch_completed":{str(completed).lower()},"kind":"strict","lease_seconds":5}}'
    )

    rails = LimitAdmissionRow(rate_reservations_json="[]")
    _mark_dispatch(rails, completed=completed)
    assert rails.rate_reservations_json == "[]"
