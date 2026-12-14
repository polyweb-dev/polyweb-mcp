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
    _dispatch_child_number,
    _mark_child_dispatch_charged,
    _mark_dispatch,
    _next_dispatch_id,
    _parent_dispatch_already_used,
    _release_child_dispatch_payload,
    _same_period,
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
    ("attempt_id", "candidate", "expected"),
    [
        ("att_1", "att_1#d1", 1),
        ("att_1", "att_1#d12", 12),
        ("att_1", "att_1", None),
        ("att_1", "att_1#d0", None),
        ("att_1", "att_1#d01", None),
        ("att_1", "att_1#d-1", None),
        ("att_1", "att_1#dx", None),
        ("att_1", "attX1#d1", None),
    ],
)
def test_dispatch_child_number_parses_only_canonical_positive_children(
    attempt_id: str, candidate: str, expected: int | None
) -> None:
    assert _dispatch_child_number(attempt_id, candidate) == expected


def test_next_dispatch_id_is_monotonic_across_stored_count_and_existing_rows() -> None:
    assert _next_dispatch_id("a", 0, []) == (1, "a#d1")
    assert _next_dispatch_id("a", 2, []) == (3, "a#d3")
    assert _next_dispatch_id("a", 0, ["a#d1", "a#d4", "a#dnotnum"]) == (5, "a#d5")


def test_child_dispatch_payload_charge_release_and_complete_preserve_prior_state() -> None:
    row = LimitAdmissionRow(rate_reservations_json='{"kind":"strict","lease_seconds":5}')
    assert not _parent_dispatch_already_used({"kind": "strict"})

    _mark_dispatch(row, completed=True)
    assert _parent_dispatch_already_used({"kind": "strict", "dispatch_completed": True})

    _mark_child_dispatch_charged(row, number=1, child_id="att#d1")
    assert _release_child_dispatch_payload(row, target_dispatch="att#d2") is False
    assert _release_child_dispatch_payload(row, target_dispatch="att#d1") is True
    assert _release_child_dispatch_payload(row, target_dispatch="att#d1") is False
    assert '"dispatch_completed":true' in (row.rate_reservations_json or "")
    assert '"dispatch_count":1' in (row.rate_reservations_json or "")

    # Uncertain prior send (dispatch_completed=False) stays incomplete when child is released.
    uncertain = LimitAdmissionRow(rate_reservations_json='{"kind":"strict","lease_seconds":5}')
    _mark_child_dispatch_charged(uncertain, number=1, child_id="u#d1")
    assert _release_child_dispatch_payload(uncertain, target_dispatch="u#d1") is True
    assert '"dispatch_completed":false' in (uncertain.rate_reservations_json or "")

    # Completing a charged child clears active_dispatch_id so it cannot be released later.
    completed_child = LimitAdmissionRow(
        rate_reservations_json='{"kind":"strict","lease_seconds":5}'
    )
    _mark_child_dispatch_charged(completed_child, number=1, child_id="c#d1")
    _mark_dispatch(completed_child, completed=True)
    assert _release_child_dispatch_payload(completed_child, target_dispatch="c#d1") is False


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


@pytest.mark.parametrize(
    ("observed_at", "reset_at", "instant", "expected"),
    [
        (
            "2026-03-20T12:00:00+00:00",
            "2026-04-15T00:00:00+00:00",
            datetime(2026, 4, 1, 12, 0, tzinfo=UTC),
            True,
        ),
        (
            "2026-03-20T12:00:00+00:00",
            "2026-04-15T00:00:00+00:00",
            datetime(2026, 4, 15, 0, 0, tzinfo=UTC),
            False,
        ),
        (
            "2026-03-20T12:00:00+00:00",
            None,
            datetime(2026, 4, 1, 0, 0, tzinfo=UTC),
            False,
        ),
    ],
    ids=["before-org-reset-past-month-1st", "at-org-reset", "no-reset-falls-back-calendar"],
)
def test_same_period_honors_explicit_reset_at_across_calendar_month(
    observed_at: str,
    reset_at: str | None,
    instant: datetime,
    expected: bool,
) -> None:
    """POLYWEBMCP-27: an explicit future reset_at stays in-period across calendar month 1st."""

    row = NativePoolRow(
        pool_id="keenable:keyed:request",
        provider="keenable",
        auth_mode=AuthMode.KEYED.value,
        native_unit=UnitKind.REQUEST.value,
        remaining_text="0",
        source="vendor_402",
        confidence=Confidence.OBSERVED.value,
        observed_at=observed_at,
        reset_at=reset_at,
    )
    assert _same_period(row, instant) is expected


def test_rate_window_bounds_and_overflow_safe_purge_helpers() -> None:
    """Config models bound window lengths; purge extractors and cutoffs never overflow."""
    import json

    from pydantic import ValidationError

    from polyweb.models.provider_limits import (
        MAX_RATE_WINDOW_SECONDS,
        RateBlock,
        RateScope,
        RateUnit,
        RateWindow,
        RateWindowName,
    )
    from polyweb.models.providers import AllocationPut, PoolCreate, PoolUpdate, RateConstraint
    from polyweb.models.schema_enums import UpstreamScope
    from polyweb.models.vault import (
        KeyPoolCreate,
        KeyPoolUpdate,
        OperationRate,
        PoolRate,
        VaultKeyCreate,
        VaultKeyUpdate,
    )
    from polyweb.persistence.limit_ledger import safe_window_cutoff, safe_window_expires_at
    from polyweb.persistence.limit_purge import (
        build_cutoff_map,
        extract_allocation_windows,
        extract_catalog_windows,
        extract_key_pool_windows,
        extract_upstream_pool_windows,
    )
    from polyweb.persistence.limit_strict import _durable_dispatch_templates

    over = MAX_RATE_WINDOW_SECONDS + 1
    # Read/value models stay unbounded so legacy >30d DB rows remain readable.
    assert PoolRate(limit=10, window_seconds=over).window_seconds == over
    assert OperationRate(rate_limit=5, rate_window_seconds=over).rate_window_seconds == over
    assert (
        RateConstraint(algorithm="rolling_window", window_seconds=over, limit=5).window_seconds
        == over
    )
    # Write contracts accept <=30d and reject >30d.
    ok_rate = PoolRate(limit=10, window_seconds=MAX_RATE_WINDOW_SECONDS)
    ok_op = {"search": OperationRate(rate_limit=5, rate_window_seconds=MAX_RATE_WINDOW_SECONDS)}
    ok_c = [
        RateConstraint(algorithm="rolling_window", window_seconds=MAX_RATE_WINDOW_SECONDS, limit=5)
    ]
    assert VaultKeyCreate(
        provider_type="keenable", label="k", auth_mode="keyless", capacity=ok_rate
    )
    assert VaultKeyUpdate(capacity=ok_rate)
    assert KeyPoolCreate(label="p", rate=ok_rate, operation_limits=ok_op)
    assert KeyPoolUpdate(rate=ok_rate, operation_limits=ok_op)
    assert PoolCreate(
        provider_type="exa",
        upstream_scope=UpstreamScope.ACCOUNT,
        pool_key="k",
        label="p",
        constraints=ok_c,
    )
    assert PoolUpdate(constraints=ok_c)
    assert AllocationPut(base_rate=5, rate_window_seconds=MAX_RATE_WINDOW_SECONDS)

    bad_rate = PoolRate(limit=10, window_seconds=over)
    bad_op = {"search": OperationRate(rate_limit=5, rate_window_seconds=over)}
    bad_c = [RateConstraint(algorithm="rolling_window", window_seconds=over, limit=5)]
    for factory in (
        lambda: VaultKeyCreate(
            provider_type="keenable", label="k", auth_mode="keyless", capacity=bad_rate
        ),
        lambda: VaultKeyUpdate(capacity=bad_rate),
        lambda: KeyPoolCreate(label="p", rate=bad_rate),
        lambda: KeyPoolCreate(label="p", operation_limits=bad_op),
        lambda: KeyPoolUpdate(rate=bad_rate),
        lambda: KeyPoolUpdate(operation_limits=bad_op),
        lambda: PoolCreate(
            provider_type="exa",
            upstream_scope=UpstreamScope.ACCOUNT,
            pool_key="k",
            label="p",
            constraints=bad_c,
        ),
        lambda: PoolUpdate(constraints=bad_c),
        lambda: AllocationPut(base_rate=5, rate_window_seconds=over),
    ):
        with pytest.raises(ValidationError):
            factory()

    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    assert safe_window_cutoff(now, 10**18) is None
    assert safe_window_cutoff(datetime(1, 1, 1, 0, 0, 5, tzinfo=UTC), 60) is None
    assert safe_window_expires_at(now, 10**18) == datetime.max.replace(tzinfo=UTC)

    alloc = extract_allocation_windows(
        [
            ("p1", "u1", "search", 3600, "kp1", "pool"),
            ("p1", "u1", "fetch", 2_592_000, "kp1", "operation"),
            ("p2", "u2", "search", 120, None, "pool"),
        ]
    )
    assert alloc == {
        "key-pool:kp1:ceiling": 3600,
        "key-pool:kp1:fetch:ceiling": 2_592_000,
        "project:p2:u2:search:ceiling": 120,
    }
    kp = extract_key_pool_windows(
        [
            (
                "kp1",
                60,
                json.dumps(["search", "fetch"]),
                json.dumps({"search": {"rate_limit": 5, "rate_window_seconds": 86_400}}),
            )
        ]
    )
    assert kp == {
        "key-pool:kp1:ceiling": 60,
        "key-pool:kp1:search:ceiling": 86_400,
        "key-pool:kp1:fetch:ceiling": 60,
    }
    upstream = extract_upstream_pool_windows(
        [
            (
                "u1",
                json.dumps(
                    [
                        {"window_seconds": 60, "limit": 10},
                        {"window": "1h", "operations": ["search"], "limit": 5},
                    ]
                ),
            ),
            ("u2", "{bad json"),
        ]
    )
    assert upstream == {"pool:u1:60": 60, "pool:u1:search:3600": 3600}
    catalog = extract_catalog_windows(
        [
            RateBlock(
                windows=[
                    RateWindow(
                        bucket_id="exa:keyed:search:requests",
                        window=RateWindowName.DAY,
                        scope=RateScope.ORG,
                        unit=RateUnit.REQUESTS,
                        limit=Decimal("100"),
                    )
                ]
            ).model_dump_json()
        ]
    )
    assert catalog == {"exa:keyed:search:requests": 86_400}
    cutoffs = build_cutoff_map({"huge": 10**18, "short": 60}, now)
    assert cutoffs == {"huge": None, "short": "2026-06-01T11:59:00+00:00"}

    admission = LimitAdmissionRow(
        rate_reservations_json=json.dumps(
            {
                "kind": "strict",
                "units_per_attempt": "2",
                "windows": [{"bucket_id": "key-pool:1:ceiling", "window_seconds": 300}],
                "native": {
                    "rate_reservations": json.dumps(
                        [{"bucket_id": "exa:keyed:1m", "window": "1m", "units": "1"}]
                    )
                },
            }
        )
    )
    assert _durable_dispatch_templates(admission) == [
        ("exa:keyed:1m", "1m", 60, Decimal("1")),
        ("key-pool:1:ceiling", "300", 300, Decimal("2")),
    ]
