"""Pure strict-reservation rules: spec validation, payloads, and replay matching.

Stored rows are built the way ``LimitRepository`` writes them
(``_admission_values`` plus the strict payload), so each replay test asks the
question the repository asks: may this replay reuse that stored reservation?
"""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from typing import cast as type_cast
from uuid import UUID

import pytest

from polyweb.models.observability import ActorType
from polyweb.models.provider_limits import (
    LOCAL_RATE_DENIAL_CODE,
    AuthMode,
    LimitAdmission,
    LimitDeniedError,
    LimitOperation,
    RateReservation,
    RateWindowName,
)
from polyweb.persistence.limit_ledger import _admission_values
from polyweb.persistence.limit_rows import LimitAdmissionRow
from polyweb.persistence.limit_strict import (
    AttemptReservation,
    StrictAttemptSpec,
    StrictReservation,
    StrictWindowSpec,
    _native_payload,
    _rails_replay_matches,
    _replay_conflict_denial,
    _strict_admission,
    _strict_attribution,
    _strict_concurrency_denial,
    _strict_native_matches,
    _strict_payload_json,
    _strict_replay,
    _strict_replay_denial,
    _strict_reservation_time,
    _strict_spec_matches,
    _strict_spec_payload,
    _strict_spec_payload_of,
    _validate_strict_spec,
)

_NOW = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
_PROJECT = UUID("00000000-0000-4000-8000-000000000001")
_CREDENTIAL = UUID("00000000-0000-4000-8000-000000000002")
_BINDING = UUID("00000000-0000-4000-8000-000000000003")
_POOL = UUID("00000000-0000-4000-8000-000000000004")
_ACTOR = UUID("00000000-0000-4000-8000-000000000005")
_OTHER = UUID("00000000-0000-4000-8000-0000000000ff")
_SEARCH = LimitOperation.SEARCH
_KEYED = AuthMode.KEYED

_SPEC = StrictAttemptSpec(
    project_id=_PROJECT,
    credential_id=_CREDENTIAL,
    binding_id=_BINDING,
    pool_id=_POOL,
    request_id="req-1",
    windows=(StrictWindowSpec("pool:p#1h", 3600, 10), StrictWindowSpec("project:a#1s", 1, 4)),
    pool_max_concurrency=2,
    project_max_concurrency=1,
    units_per_attempt=Decimal("1"),
    lease_seconds=300,
    actor_type=ActorType.HUMAN,
    actor_id=_ACTOR,
)

_ADMISSION = LimitAdmission(
    attempt_id="att-1",
    provider="exa",
    operation=_SEARCH,
    auth_mode=_KEYED,
    pool_id="exa:keyed:credit",
    reserved_crd=Decimal("2.5"),
    reserved_native=Decimal("3"),
    created_at=_NOW,
    expires_at=_NOW + timedelta(seconds=300),
    rate_reservations=[
        RateReservation(bucket_id="exa:search#1s", window=RateWindowName.SECOND),
        RateReservation(bucket_id="exa:search#1m", window=RateWindowName.MINUTE, units=Decimal(2)),
    ],
    project_id=_PROJECT,
    credential_id=_CREDENTIAL,
    binding_id=_BINDING,
    upstream_pool_id=_POOL,
    request_id="req-1",
    actor_type=ActorType.HUMAN,
    actor_id=_ACTOR,
)


def _rails_row(admission: LimitAdmission = _ADMISSION, **overrides: Any) -> LimitAdmissionRow:
    """Return the admission row the repository writes for a rails reservation."""

    return LimitAdmissionRow(**{**_admission_values(admission), **overrides})


def _strict_row(
    spec: StrictAttemptSpec = _SPEC,
    *,
    native: LimitAdmission | None = None,
    **overrides: Any,
) -> LimitAdmissionRow:
    """Return the admission row the repository writes for a strict (or unified) attempt."""

    core = _strict_admission(
        attempt_id="att-1",
        provider="exa",
        operation=_SEARCH,
        auth_mode=_KEYED,
        spec=spec,
        created_at=_NOW,
    )
    payload = _strict_spec_payload(spec)
    if native is not None:
        payload["native"] = _native_payload(native)
    values = {**_admission_values(core), "rate_reservations_json": _strict_payload_json(payload)}
    return LimitAdmissionRow(**{**values, **overrides})


# ----------------------------------------------------------- spec validation


def test_valid_spec_and_boundary_values_pass_validation() -> None:
    _validate_strict_spec(_SPEC)
    _validate_strict_spec(
        replace(
            _SPEC,
            units_per_attempt=Decimal("0"),
            lease_seconds=1,
            windows=(StrictWindowSpec("pool:p", 1, 0),),
            pool_max_concurrency=1,
            project_max_concurrency=1,
        )
    )
    _validate_strict_spec(replace(_SPEC, pool_id=None, pool_max_concurrency=None, windows=()))


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"project_id": None}, "project, credential, and binding"),
        ({"credential_id": None}, "project, credential, and binding"),
        ({"binding_id": None}, "project, credential, and binding"),
        ({"actor_type": None}, "verified actor"),
        ({"actor_id": None}, "verified actor"),
        ({"units_per_attempt": Decimal("-0.1")}, "units must not be negative"),
        ({"lease_seconds": 0}, "at least one second"),
        ({"windows": (StrictWindowSpec("", 60, 1),)}, "needs a bucket id"),
        ({"windows": (StrictWindowSpec("pool:p", 0, 1),)}, "pool:p: strict window must be"),
        ({"windows": (StrictWindowSpec("pool:p", 60, -1),)}, "pool:p: strict limit must not"),
        (
            {"windows": (StrictWindowSpec("pool:p", 60, 1), StrictWindowSpec("pool:p", 1, 1))},
            "must not repeat a bucket id",
        ),
        ({"pool_id": None}, "pool_concurrent_cap requires an upstream pool id"),
        ({"pool_max_concurrency": 0}, "pool concurrency cap must be positive"),
        ({"project_max_concurrency": 0}, "project concurrency cap must be positive"),
    ],
)
def test_validator_rejects_a_malformed_spec(change: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        _validate_strict_spec(type_cast(StrictAttemptSpec, replace(_SPEC, **change)))


def test_validator_checks_windows_before_concurrency_caps() -> None:
    spec = replace(_SPEC, windows=(StrictWindowSpec("pool:p", 0, 1),), project_max_concurrency=0)
    with pytest.raises(ValueError, match="pool:p: strict window must be"):
        _validate_strict_spec(spec)


# ------------------------------------------------------------ stored payload


def test_spec_payload_persists_every_replay_relevant_field() -> None:
    assert _strict_spec_payload(_SPEC) == {
        "kind": "strict",
        "units_per_attempt": "1",
        "lease_seconds": 300,
        "pool_max_concurrency": 2,
        "project_max_concurrency": 1,
        "actor_type": "human",
        "actor_id": str(_ACTOR),
        "windows": [
            {"bucket_id": "pool:p#1h", "window_seconds": 3600, "limit_units": 10},
            {"bucket_id": "project:a#1s", "window_seconds": 1, "limit_units": 4},
        ],
    }
    anonymous = replace(_SPEC, actor_type=None, actor_id=None, windows=())
    assert _strict_spec_payload(anonymous)["actor_type"] is None
    assert _strict_spec_payload(anonymous)["actor_id"] is None
    assert _strict_spec_payload(anonymous)["windows"] == []


def test_strict_attribution_names_project_credential_binding_pool_and_actor() -> None:
    assert _strict_attribution(_SPEC, request_id="req-9") == {
        "project_id": str(_PROJECT),
        "credential_id": str(_CREDENTIAL),
        "binding_id": str(_BINDING),
        "upstream_pool_id": str(_POOL),
        "request_id": "req-9",
        "actor_type": "human",
        "actor_id": str(_ACTOR),
    }
    unpooled = _strict_attribution(
        replace(_SPEC, pool_id=None, actor_type=None, actor_id=None), request_id=None
    )
    assert (unpooled["upstream_pool_id"], unpooled["request_id"]) == (None, None)
    assert (unpooled["actor_type"], unpooled["actor_id"]) == (None, None)


def test_payload_json_is_compact_and_key_sorted() -> None:
    assert _strict_payload_json({"b": 1, "a": [1, 2]}) == '{"a":[1,2],"b":1}'


@pytest.mark.parametrize("stored", [None, "", "{not json", "[1]", '{"kind": "rails"}', "{}"])
def test_non_strict_stored_payload_decodes_to_none(stored: str | None) -> None:
    assert _strict_spec_payload_of(stored) is None


def test_strict_stored_payload_decodes_to_its_dict() -> None:
    assert _strict_spec_payload_of('{"kind":"strict","lease_seconds":5}') == {
        "kind": "strict",
        "lease_seconds": 5,
    }


def test_native_payload_records_the_whole_native_obligation() -> None:
    assert _native_payload(_ADMISSION) == {
        "pool_id": "exa:keyed:credit",
        "reserved_crd": "2.5",
        "reserved_native": "3",
        "rate_reservations": (
            '[{"bucket_id": "exa:search#1s", "window": "1s", "units": "1"}, '
            '{"bucket_id": "exa:search#1m", "window": "1m", "units": "2"}]'
        ),
        "actor_type": "human",
        "actor_id": str(_ACTOR),
    }
    bare = _ADMISSION.model_copy(
        update={"reserved_crd": Decimal("0"), "reserved_native": None, "actor_type": None}
    )
    payload = _native_payload(bare.model_copy(update={"actor_id": None}))
    assert (payload["reserved_crd"], payload["reserved_native"]) == ("0", None)
    assert (payload["actor_type"], payload["actor_id"]) == (None, None)


# --------------------------------------------------------- strict spec replay


def test_stored_spec_matches_the_same_spec_in_any_window_order() -> None:
    stored = _strict_payload_json(_strict_spec_payload(_SPEC))
    assert _strict_spec_matches(stored, _SPEC)
    assert _strict_spec_matches(stored, replace(_SPEC, windows=_SPEC.windows[::-1]))
    anonymous = replace(_SPEC, actor_type=None, actor_id=None, pool_max_concurrency=None)
    assert _strict_spec_matches(_strict_payload_json(_strict_spec_payload(anonymous)), anonymous)


def test_stored_spec_numbers_decode_from_text() -> None:
    stored = _strict_spec_payload(_SPEC)
    stored.update(units_per_attempt=1, lease_seconds="300", pool_max_concurrency="2")
    stored["project_max_concurrency"] = "1"
    stored["windows"] = [
        {"bucket_id": "pool:p#1h", "window_seconds": "3600", "limit_units": "10"},
        {"bucket_id": "project:a#1s", "window_seconds": 1.0, "limit_units": 4},
    ]
    assert _strict_spec_matches(_strict_payload_json(stored), _SPEC)


@pytest.mark.parametrize(
    "change",
    [
        {"units_per_attempt": Decimal("2")},
        {"lease_seconds": 301},
        {"pool_max_concurrency": 3},
        {"pool_max_concurrency": None},
        {"project_max_concurrency": 2},
        {"project_max_concurrency": None},
        {"windows": (StrictWindowSpec("pool:p#1h", 3600, 10),)},
        {"windows": (StrictWindowSpec("pool:q#1h", 3600, 10), _SPEC.windows[1])},
        {"windows": (StrictWindowSpec("pool:p#1h", 60, 10), _SPEC.windows[1])},
        {"windows": (StrictWindowSpec("pool:p#1h", 3600, 11), _SPEC.windows[1])},
        {"actor_type": ActorType.PROJECT_API_KEY},
        {"actor_type": None},
        {"actor_id": _OTHER},
        {"actor_id": None},
    ],
)
def test_stored_spec_differing_in_any_field_does_not_match(change: dict[str, Any]) -> None:
    stored = _strict_payload_json(_strict_spec_payload(_SPEC))
    assert not _strict_spec_matches(stored, replace(_SPEC, **change))


@pytest.mark.parametrize(
    "stored",
    [
        None,
        "",
        "{not json",
        "[]",
        '{"kind": "rails"}',
        '{"kind": "strict"}',
        '{"kind": "strict", "units_per_attempt": "x", "lease_seconds": 300}',
        '{"kind": "strict", "units_per_attempt": "1", "lease_seconds": "soon"}',
        '{"kind": "strict", "units_per_attempt": "1", "lease_seconds": 300, "windows": [null]}',
        '{"kind": "strict", "units_per_attempt": "1", "lease_seconds": 300, "windows": [{}]}',
    ],
)
def test_unreadable_stored_spec_never_matches(stored: str | None) -> None:
    assert not _strict_spec_matches(stored, _SPEC)


# --------------------------------------------------------------- rails replay


def test_rails_replay_matches_the_reservation_it_wrote() -> None:
    assert _rails_replay_matches(_rails_row(), _ADMISSION)
    reordered = _ADMISSION.model_copy(
        update={"rate_reservations": _ADMISSION.rate_reservations[::-1]}
    )
    assert _rails_replay_matches(_rails_row(), reordered)


def test_unattributed_rails_replay_matches_its_null_columns() -> None:
    bare = _ADMISSION.model_copy(
        update={
            "project_id": None,
            "credential_id": None,
            "binding_id": None,
            "upstream_pool_id": None,
            "request_id": None,
            "pool_id": None,
            "reserved_crd": Decimal("0"),
            "reserved_native": None,
            "rate_reservations": [],
        }
    )
    row = _rails_row(bare)
    assert _rails_replay_matches(row, bare)
    unreadable_crd = _rails_row(bare, reserved_crd_text="garbage")
    assert _rails_replay_matches(unreadable_crd, bare)


@pytest.mark.parametrize(
    "change",
    [
        {"pool_id": "exa:keyless:credit"},
        {"provider": "tavily"},
        {"operation": LimitOperation.FETCH},
        {"auth_mode": AuthMode.KEYLESS},
        {"project_id": _OTHER},
        {"project_id": None},
        {"credential_id": _OTHER},
        {"binding_id": _OTHER},
        {"upstream_pool_id": _OTHER},
        {"request_id": "req-2"},
        {"request_id": None},
        {"actor_type": ActorType.PROJECT_API_KEY},
        {"actor_id": _OTHER},
        {"reserved_crd": Decimal("2.4")},
        {"reserved_native": Decimal("4")},
        {"reserved_native": None},
        {"rate_reservations": _ADMISSION.rate_reservations[:1]},
        {
            "rate_reservations": [
                RateReservation(bucket_id="exa:search#1s", window=RateWindowName.SECOND),
                RateReservation(bucket_id="exa:search#1m", window=RateWindowName.HOUR, units=2),
            ]
        },
        {
            "rate_reservations": [
                RateReservation(bucket_id="exa:search#1s", window=RateWindowName.SECOND),
                RateReservation(bucket_id="exa:search#1m", window=RateWindowName.MINUTE, units=3),
            ]
        },
        {
            "rate_reservations": [
                RateReservation(bucket_id="exa:other#1s", window=RateWindowName.SECOND),
                RateReservation(bucket_id="exa:search#1m", window=RateWindowName.MINUTE, units=2),
            ]
        },
    ],
)
def test_rails_replay_differing_in_any_field_is_a_conflict(change: dict[str, Any]) -> None:
    assert not _rails_replay_matches(_rails_row(), _ADMISSION.model_copy(update=change))


def test_strict_row_is_never_a_rails_replay() -> None:
    row = _rails_row(rate_reservations_json='{"kind":"strict"}')
    assert not _rails_replay_matches(row, _ADMISSION)


def test_rails_conflict_denial_is_a_non_retryable_local_429() -> None:
    denial = _replay_conflict_denial(_ADMISSION)
    assert isinstance(denial, LimitDeniedError)
    assert (denial.refusal, denial.reasons, denial.status_code) == (
        "rate",
        ["attempt_identity_conflict"],
        429,
    )
    assert denial.error.provider == "exa"
    assert denial.error.code == LOCAL_RATE_DENIAL_CODE
    assert denial.error.retryable is False
    assert denial.error.status_code == 429
    assert denial.error.details == {
        "origin": "local",
        "refusal": "rate",
        "reasons": ["attempt_identity_conflict"],
    }


# ------------------------------------------------------- native obligation replay


def test_strict_only_row_replays_only_without_a_native_admission() -> None:
    stored = _strict_row().rate_reservations_json
    assert _strict_native_matches(stored, None)
    assert not _strict_native_matches(stored, _ADMISSION)


def test_unified_row_replays_only_with_the_same_native_admission() -> None:
    stored = _strict_row(native=_ADMISSION).rate_reservations_json
    assert _strict_native_matches(stored, _ADMISSION)
    reordered = _ADMISSION.model_copy(
        update={"rate_reservations": _ADMISSION.rate_reservations[::-1]}
    )
    assert _strict_native_matches(stored, reordered)
    assert not _strict_native_matches(stored, None)


def test_unified_row_with_zero_credits_and_no_actor_matches() -> None:
    bare = _ADMISSION.model_copy(
        update={
            "reserved_crd": Decimal("0"),
            "reserved_native": None,
            "actor_type": None,
            "actor_id": None,
            "pool_id": None,
            "rate_reservations": [],
        }
    )
    payload = {**_strict_spec_payload(_SPEC), "native": {}}
    assert _strict_native_matches(_strict_payload_json(payload), bare)
    payload["native"] = _native_payload(bare)
    assert _strict_native_matches(_strict_payload_json(payload), bare)


@pytest.mark.parametrize(
    "change",
    [
        {"pool_id": "exa:keyless:credit"},
        {"reserved_crd": Decimal("2.4")},
        {"reserved_native": Decimal("4")},
        {"reserved_native": None},
        {"actor_type": ActorType.PROJECT_API_KEY},
        {"actor_type": None},
        {"actor_id": _OTHER},
        {"actor_id": None},
        {"rate_reservations": _ADMISSION.rate_reservations[:1]},
        {
            "rate_reservations": [
                RateReservation(bucket_id="exa:search#1s", window=RateWindowName.DAY),
                RateReservation(bucket_id="exa:search#1m", window=RateWindowName.MINUTE, units=2),
            ]
        },
        {
            "rate_reservations": [
                RateReservation(bucket_id="exa:search#1s", window=RateWindowName.SECOND, units=5),
                RateReservation(bucket_id="exa:search#1m", window=RateWindowName.MINUTE, units=2),
            ]
        },
    ],
)
def test_native_obligation_differing_in_any_field_does_not_match(change: dict[str, Any]) -> None:
    stored = _strict_row(native=_ADMISSION).rate_reservations_json
    assert not _strict_native_matches(stored, _ADMISSION.model_copy(update=change))


@pytest.mark.parametrize(
    "stored",
    [None, "", "{bad", '{"kind": "rails"}', '{"kind": "strict", "native": "funds"}'],
)
def test_unreadable_native_obligation_never_matches(stored: str | None) -> None:
    assert not _strict_native_matches(stored, _ADMISSION)


def test_missing_payload_never_matches_even_without_native() -> None:
    assert not _strict_native_matches(None, None)
    assert not _strict_native_matches('{"kind": "rails"}', None)


# -------------------------------------------------------------- strict replay


def _replay(
    row: LimitAdmissionRow,
    *,
    spec: StrictAttemptSpec = _SPEC,
    admission: LimitAdmission | None = None,
    provider: str = "exa",
    operation: LimitOperation = _SEARCH,
    auth_mode: AuthMode = _KEYED,
) -> StrictReservation | LimitDeniedError:
    return _strict_replay(
        row,
        provider=provider,
        operation=operation,
        auth_mode=auth_mode,
        spec=spec,
        now=_NOW + timedelta(seconds=5),
        admission=admission,
    )


def _reason(outcome: StrictReservation | LimitDeniedError) -> str:
    assert isinstance(outcome, LimitDeniedError)
    return outcome.reasons[0]


def test_matching_reserved_replay_reuses_the_stored_reservation() -> None:
    outcome = _replay(_strict_row())
    assert outcome == StrictReservation(
        attempt_id="att-1",
        bucket_ids=("pool:p#1h", "project:a#1s"),
        pool_id=_POOL,
        created_at=_NOW,
        state="reserved",
        idempotent=True,
    )
    assert isinstance(outcome, StrictReservation)
    assert outcome.charge_next_dispatch is None
    assert outcome.complete_dispatch is None


def test_replay_without_pool_or_readable_stamp_uses_spec_and_now() -> None:
    spec = replace(_SPEC, pool_id=None, pool_max_concurrency=None)
    outcome = _replay(_strict_row(spec, created_at="not-a-time"), spec=spec)
    assert isinstance(outcome, StrictReservation)
    assert outcome.pool_id is None
    assert outcome.created_at == _NOW + timedelta(seconds=5)


def test_unified_replay_requires_the_same_native_admission() -> None:
    row = _strict_row(native=_ADMISSION)
    assert isinstance(_replay(row, admission=_ADMISSION), StrictReservation)
    changed = _ADMISSION.model_copy(update={"reserved_crd": Decimal("9")})
    assert _reason(_replay(row, admission=changed)) == "attempt_spec_conflict"


@pytest.mark.parametrize(
    "native",
    [
        {"pool_id": "exa:keyless:credit", "reserved_crd": {}},
        {"pool_id": "exa:keyed:credit", "reserved_crd": "9", "reserved_native": {}},
    ],
)
def test_earlier_native_mismatch_is_a_conflict_before_a_malformed_amount(
    native: dict[str, Any],
) -> None:
    """Pool, then credits, then native amount: the first mismatch decides the replay."""

    payload = {**_strict_spec_payload(_SPEC), "native": native}
    row = _strict_row(rate_reservations_json=_strict_payload_json(payload))
    assert not _strict_native_matches(row.rate_reservations_json, _ADMISSION)
    assert _reason(_replay(row, admission=_ADMISSION)) == "attempt_spec_conflict"


@pytest.mark.parametrize("state", ["finalized", "released"])
def test_settled_attempt_replay_is_refused(state: str) -> None:
    assert _reason(_replay(_strict_row(state=state))) == "attempt_already_settled"


@pytest.mark.parametrize(
    "replay",
    [
        {"provider": "tavily"},
        {"operation": LimitOperation.FETCH},
        {"auth_mode": AuthMode.KEYLESS},
        {"spec": replace(_SPEC, project_id=_OTHER)},
        {"spec": replace(_SPEC, credential_id=_OTHER)},
        {"spec": replace(_SPEC, binding_id=_OTHER)},
        {"spec": replace(_SPEC, pool_id=_OTHER)},
        {"spec": replace(_SPEC, request_id="req-2")},
    ],
)
def test_replay_with_another_identity_is_refused(replay: dict[str, Any]) -> None:
    assert _reason(_replay(_strict_row(), **replay)) == "attempt_identity_conflict"


def test_replay_with_another_spec_or_native_obligation_is_refused() -> None:
    assert _reason(_replay(_strict_row(), spec=replace(_SPEC, lease_seconds=9))) == (
        "attempt_spec_conflict"
    )
    assert _reason(_replay(_strict_row(), admission=_ADMISSION)) == "attempt_spec_conflict"


@pytest.mark.parametrize(
    ("row", "label"),
    [
        (_strict_row(), f"pool:{_POOL}"),
        (_strict_row(upstream_pool_id=None), f"project:{_PROJECT}"),
        (_strict_row(upstream_pool_id=""), f"project:{_PROJECT}"),
        (None, "attempt"),
    ],
)
def test_replay_denial_names_the_pool_then_project_scope(
    row: LimitAdmissionRow | None, label: str
) -> None:
    denial = _strict_replay_denial(row, reason="attempt_spec_conflict")
    assert denial.error.provider == label
    assert (denial.refusal, denial.reasons) == ("rate", ["attempt_spec_conflict"])
    assert (denial.error.code, denial.error.retryable) == (LOCAL_RATE_DENIAL_CODE, False)
    assert denial.error.status_code == 429
    assert denial.error.details == {
        "origin": "local",
        "refusal": "rate",
        "reasons": ["attempt_spec_conflict"],
    }


# ------------------------------------------------------- admission and denials


def test_strict_admission_holds_no_funds_and_carries_full_attribution() -> None:
    admission = _strict_admission(
        attempt_id="att-7",
        provider="exa",
        operation=_SEARCH,
        auth_mode=_KEYED,
        spec=replace(_SPEC, lease_seconds=1),
        created_at=_NOW,
    )
    assert admission == LimitAdmission(
        attempt_id="att-7",
        provider="exa",
        operation=_SEARCH,
        auth_mode=_KEYED,
        pool_id=None,
        reserved_crd=Decimal("0"),
        reserved_native=None,
        state="reserved",
        created_at=_NOW,
        expires_at=_NOW + timedelta(seconds=1),
        rate_reservations=[],
        local_only=False,
        project_id=_PROJECT,
        credential_id=_CREDENTIAL,
        binding_id=_BINDING,
        upstream_pool_id=_POOL,
        request_id="req-1",
        actor_type=ActorType.HUMAN,
        actor_id=_ACTOR,
    )


def test_reservation_time_never_moves_behind_the_post_lock_clock() -> None:
    later = _NOW + timedelta(seconds=1)
    assert _strict_reservation_time(None, _NOW) == _NOW
    assert _strict_reservation_time(_NOW - timedelta(seconds=1), _NOW) == _NOW
    assert _strict_reservation_time(_NOW, _NOW) == _NOW
    assert _strict_reservation_time(later, _NOW) == later


def test_concurrency_denial_is_a_retryable_local_429_naming_the_cap() -> None:
    denial = _strict_concurrency_denial(_SPEC, "pool_concurrent_cap")
    assert denial.error.provider == f"pool:{_POOL}"
    assert (denial.refusal, denial.reasons) == ("rate", ["pool_concurrent_cap"])
    assert (denial.error.code, denial.error.retryable) == (LOCAL_RATE_DENIAL_CODE, True)
    assert denial.error.status_code == 429
    assert denial.error.details == {
        "origin": "local",
        "refusal": "rate",
        "reasons": ["pool_concurrent_cap"],
    }
    unpooled = _strict_concurrency_denial(replace(_SPEC, pool_id=None), "project_concurrent_cap")
    assert unpooled.error.provider == f"project:{_PROJECT}"


def test_attempt_reservation_exposes_its_strict_half() -> None:
    assert AttemptReservation(attempt_id="a").bucket_ids == ()
    assert AttemptReservation(attempt_id="a").idempotent is False
    assert AttemptReservation(attempt_id="a").dispatch_id is None
    assert AttemptReservation(attempt_id="a").charge_next_dispatch is None

    async def charge() -> StrictReservation:
        return strict

    strict = StrictReservation(
        attempt_id="a",
        bucket_ids=("pool:p",),
        pool_id=None,
        created_at=_NOW,
        state="reserved",
        idempotent=True,
        dispatch_id="a#d1",
        charge_next_dispatch=charge,
    )
    reservation = AttemptReservation(attempt_id="a", strict=strict)
    assert reservation.bucket_ids == ("pool:p",)
    assert reservation.idempotent is True
    assert reservation.dispatch_id == "a#d1"
    assert reservation.charge_next_dispatch is charge
    assert not AttemptReservation(
        attempt_id="a", strict=replace(strict, idempotent=False)
    ).idempotent
