"""Pure value helpers of the limit repository: no database."""

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from polyweb.models.contracts import UnitKind
from polyweb.models.provider_limits import AuthMode, Confidence, NativeUsageSnapshot
from polyweb.persistence.limit_repository import (
    _bounded_estimate,
    _child_dispatch_window_seconds,
    _decimal,
    _decode_detail,
    _dispatch_attribution,
    _mark_dispatch,
)
from polyweb.persistence.limit_rows import LimitAdmissionRow, NativePoolRow, RateAttemptRow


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


@pytest.mark.parametrize(
    ("trusted_allowance_text", "expected_allowance"),
    [
        (None, None),
        ("0", Decimal("0")),
        ("10", Decimal("10")),
    ],
)
def test_bounded_estimate_preserves_trusted_allowance_state(
    trusted_allowance_text: str | None,
    expected_allowance: Decimal | None,
) -> None:
    """An accepted lower estimate never invents an allowance for an unknown trusted row."""

    trusted_reset = datetime(2026, 4, 1, 0, 0, tzinfo=UTC)
    estimate_reset = datetime(2026, 5, 1, 0, 0, tzinfo=UTC)
    row = NativePoolRow(
        pool_id="parallel:keyed:USD",
        provider="parallel",
        auth_mode=AuthMode.KEYED.value,
        native_unit=UnitKind.USD.value,
        remaining_text="4",
        allowance_text=trusted_allowance_text,
        source="vendor_api",
        confidence=Confidence.OBSERVED.value,
        reset_at=trusted_reset.isoformat(),
    )
    estimate = NativeUsageSnapshot(
        pool_id="parallel:keyed:USD",
        provider="parallel",
        auth_mode=AuthMode.KEYED,
        native_unit=UnitKind.USD,
        observed_at=datetime(2026, 3, 10, 12, 1, tzinfo=UTC),
        remaining=Decimal("3"),
        allowance=Decimal("1000"),
        source="local_estimate",
        confidence=Confidence.ESTIMATED,
        reset_at=estimate_reset,
    )

    bounded = _bounded_estimate(row, estimate, Decimal("4"))

    assert bounded is not None
    assert bounded.allowance == expected_allowance
    assert bounded.remaining == Decimal("3")
    assert bounded.confidence is Confidence.ESTIMATED
    assert bounded.source == "vendor_api"
    assert bounded.reset_at == trusted_reset
