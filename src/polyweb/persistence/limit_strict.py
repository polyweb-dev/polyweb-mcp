"""Strict pool/project attempt reservations: specs, validation, and replay.

A strict reservation debits declared pool/project windows and holds a
concurrency slot for one provider attempt. The execution service precomputes
the :class:`StrictAttemptSpec`; :class:`~polyweb.persistence.limit_repository.LimitRepository`
rechecks it inside its ``BEGIN IMMEDIATE`` transaction. This module holds the
spec and reservation contracts plus the pure helpers that validate a spec,
persist and decode its payload, decide whether an idempotent replay may reuse
a stored reservation, and build the typed local denials.
"""

import json
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, NamedTuple
from typing import cast as type_cast
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from polyweb.models.contracts import ProviderError
from polyweb.models.observability import ActorType
from polyweb.models.provider_limits import (
    DEFAULT_ATTEMPT_LEASE_SECONDS,
    LOCAL_RATE_DENIAL_CODE,
    AuthMode,
    LimitAdmission,
    LimitDeniedError,
    LimitOperation,
    RateReservation,
)
from polyweb.persistence.limit_ledger import (
    _WINDOW_SECONDS,
    _decimal,
    _dump,
    _instant,
    _load_reservations,
    _optional_text,
    _require_actor,
    _text,
)
from polyweb.persistence.limit_rows import LimitAdmissionRow


@dataclass(frozen=True)
class StrictWindowSpec:
    """One declared strict window the reservation must satisfy.

    The bucket is a pool- or project-scoped unit counter (``project:``,
    ``pool:`` prefix in the bucket id) and ``limit_units`` is a numeric,
    nonnegative strict ceiling; a reservation unit of ``1`` is one provider
    attempt.
    """

    bucket_id: str
    window_seconds: int
    limit_units: int


@dataclass(frozen=True)
class StrictAttemptSpec:
    """Precomputed strict reservation of one attempt against pool and project windows.

    The execution service derives every field from durable binding, pool,
    allocation, and constraint rows before asking the store; this object
    carries no trust: the repository rechecks every window inside its
    ``BEGIN IMMEDIATE`` transaction. ``actor_type``/``actor_id`` name the
    verified principal that owns the attempt; the strict payload and the
    settled capacity rows persist them alongside project, credential, binding,
    pool, and request attribution.
    """

    project_id: UUID
    credential_id: UUID
    binding_id: UUID
    pool_id: UUID | None = None
    request_id: str | None = None
    windows: tuple[StrictWindowSpec, ...] = ()
    pool_max_concurrency: int | None = None
    project_max_concurrency: int | None = None
    units_per_attempt: Decimal = Decimal("1")
    lease_seconds: int = DEFAULT_ATTEMPT_LEASE_SECONDS
    actor_type: ActorType | None = None
    actor_id: UUID | None = None


@dataclass(frozen=True)
class StrictReservation:
    """The stored reservation outcome of one strict attempt or retry dispatch.

    ``state`` reports the persisted admission state: only ``reserved`` holds
    dispatchable capacity, ``released``/``completed``/``failed`` name a settled
    attempt whose replay must never grant fresh capacity. ``dispatch_id`` is
    ``None`` for the initial attempt reservation and ``<attempt_id>#d<n>`` for
    a charged retry dispatch. ``charge_next_dispatch`` lets a dispatch path
    record one more actual upstream send under the same attempt before the send
    happens; ``release_dispatch`` undoes only this dispatch when it was never
    sent.
    """

    attempt_id: str
    bucket_ids: tuple[str, ...]
    pool_id: UUID | None
    created_at: datetime
    state: str
    idempotent: bool = False
    dispatch_id: str | None = None
    charge_next_dispatch: Callable[[], Awaitable["StrictReservation"]] | None = field(
        default=None, compare=False, repr=False
    )
    complete_dispatch: Callable[[], Awaitable[None]] | None = field(
        default=None, compare=False, repr=False
    )
    release_dispatch: Callable[[], Awaitable[bool]] | None = field(
        default=None, compare=False, repr=False
    )


@dataclass(frozen=True)
class AttemptReservation:
    """One atomic admission lifecycle covering native funds and strict caps.

    The native admission carries the rails reservation (funds, rate units,
    audit attribution); the strict reservation carries the pool/project
    windows and concurrency identity. Both share one attempt id and one
    transaction, so a strict denial never leaves a native reservation behind.
    """

    attempt_id: str
    admission: LimitAdmission | None = None
    strict: StrictReservation | None = None

    @property
    def bucket_ids(self) -> tuple[str, ...]:
        return () if self.strict is None else self.strict.bucket_ids

    @property
    def idempotent(self) -> bool:
        return bool(self.strict is not None and self.strict.idempotent)

    @property
    def dispatch_id(self) -> str | None:
        return None if self.strict is None else self.strict.dispatch_id

    @property
    def charge_next_dispatch(self) -> Callable[[], Awaitable["StrictReservation"]] | None:
        return None if self.strict is None else self.strict.charge_next_dispatch


def _actor_values(
    actor_type: ActorType | None, actor_id: UUID | None
) -> tuple[str | None, str | None]:
    """Return the stored text of one verified actor, ``None`` where absent."""

    return (None if actor_type is None else actor_type.value, _optional_text(actor_id))


def _strict_spec_payload(spec: StrictAttemptSpec) -> dict[str, Any]:
    """Return the strict spec summary persisted on the admission row.

    The payload rides the existing ``rate_reservations_json`` column (the
    settled capacity tables have no dedicated spec columns); the rails decoder
    skips it, so a strict row never becomes a rails window list.
    """

    actor_type, actor_id = _actor_values(spec.actor_type, spec.actor_id)
    return {
        "kind": "strict",
        "units_per_attempt": str(spec.units_per_attempt),
        "lease_seconds": spec.lease_seconds,
        "pool_max_concurrency": spec.pool_max_concurrency,
        "project_max_concurrency": spec.project_max_concurrency,
        "actor_type": actor_type,
        "actor_id": actor_id,
        "windows": [
            {
                "bucket_id": window.bucket_id,
                "window_seconds": window.window_seconds,
                "limit_units": window.limit_units,
            }
            for window in spec.windows
        ],
    }


def _strict_spec_matches(stored_json: str | None, spec: StrictAttemptSpec) -> bool:
    """Return whether a stored strict payload equals the replaying spec."""

    try:
        payload = json.loads(stored_json) if stored_json else None
    except ValueError:
        return False
    if not isinstance(payload, dict) or payload.get("kind") != "strict":
        return False
    try:
        stored = _StrictSpecState.model_from_payload(payload)
    except (ArithmeticError, ValueError, TypeError, KeyError):
        return False
    return stored.matches(spec)


class _StrictSpecState:
    """Decoded strict payload used to validate an idempotent replay."""

    __slots__ = (
        "actor_id",
        "actor_type",
        "lease_seconds",
        "pool_max_concurrency",
        "project_max_concurrency",
        "units_per_attempt",
        "windows",
    )

    def __init__(
        self,
        *,
        units_per_attempt: Decimal,
        lease_seconds: int,
        pool_max_concurrency: int | None,
        project_max_concurrency: int | None,
        windows: frozenset[tuple[str, int, int]],
        actor_type: str | None = None,
        actor_id: str | None = None,
    ) -> None:
        self.units_per_attempt = units_per_attempt
        self.lease_seconds = lease_seconds
        self.pool_max_concurrency = pool_max_concurrency
        self.project_max_concurrency = project_max_concurrency
        self.windows = windows
        self.actor_type = actor_type
        self.actor_id = actor_id

    @classmethod
    def model_from_payload(cls, payload: dict[str, Any]) -> "_StrictSpecState":
        units = Decimal(str(payload["units_per_attempt"]))
        lease = int(payload["lease_seconds"])
        pool_cap = payload.get("pool_max_concurrency")
        project_cap = payload.get("project_max_concurrency")
        windows: set[tuple[str, int, int]] = set()
        for item in payload.get("windows", []):
            windows.add(
                (
                    str(item["bucket_id"]),
                    int(item["window_seconds"]),
                    int(item["limit_units"]),
                )
            )
        return cls(
            units_per_attempt=units,
            lease_seconds=lease,
            pool_max_concurrency=None if pool_cap is None else int(pool_cap),
            project_max_concurrency=None if project_cap is None else int(project_cap),
            windows=frozenset(windows),
            actor_type=None if payload.get("actor_type") is None else str(payload["actor_type"]),
            actor_id=None if payload.get("actor_id") is None else str(payload["actor_id"]),
        )

    def matches(self, spec: StrictAttemptSpec) -> bool:
        incoming = frozenset(
            (window.bucket_id, window.window_seconds, window.limit_units) for window in spec.windows
        )
        return (
            self.units_per_attempt,
            self.lease_seconds,
            self.pool_max_concurrency,
            self.project_max_concurrency,
            self.windows,
            (self.actor_type, self.actor_id),
        ) == (
            spec.units_per_attempt,
            spec.lease_seconds,
            spec.pool_max_concurrency,
            spec.project_max_concurrency,
            incoming,
            _actor_values(spec.actor_type, spec.actor_id),
        )


def _strict_attribution(spec: StrictAttemptSpec, *, request_id: str | None) -> dict[str, Any]:
    """Return the attribution column values one strict attempt writes."""

    actor_type, actor_id = _actor_values(spec.actor_type, spec.actor_id)
    return {
        "project_id": str(spec.project_id),
        "credential_id": str(spec.credential_id),
        "binding_id": str(spec.binding_id),
        "upstream_pool_id": _optional_text(spec.pool_id),
        "request_id": request_id,
        "actor_type": actor_type,
        "actor_id": actor_id,
    }


def _validate_strict_spec(spec: StrictAttemptSpec) -> None:
    """Reject a malformed strict spec before any transaction starts."""

    if spec.project_id is None or spec.credential_id is None or spec.binding_id is None:
        raise ValueError("a strict attempt spec must name its project, credential, and binding")
    _require_actor(spec.actor_type, spec.actor_id)
    if spec.units_per_attempt < 0:
        raise ValueError("attempt units must not be negative")
    if spec.lease_seconds < 1:
        raise ValueError("the attempt lease must be at least one second")
    _validate_strict_windows(spec.windows)
    _validate_strict_caps(spec)


def _validate_strict_windows(windows: tuple[StrictWindowSpec, ...]) -> None:
    """Reject a strict window list with a malformed or repeated bucket."""

    for window in windows:
        if not window.bucket_id:
            raise ValueError("a strict window needs a bucket id")
        if window.window_seconds < 1:
            raise ValueError(f"{window.bucket_id}: strict window must be at least one second")
        if window.limit_units < 0:
            raise ValueError(f"{window.bucket_id}: strict limit must not be negative")
    distinct = {window.bucket_id for window in windows}
    if len(distinct) != len(windows):
        raise ValueError("strict windows must not repeat a bucket id")


def _validate_strict_caps(spec: StrictAttemptSpec) -> None:
    """Reject a non-positive concurrency cap or a pool cap without a pool."""

    if spec.pool_max_concurrency is not None and spec.pool_id is None:
        raise ValueError("pool_concurrent_cap requires an upstream pool id")
    if spec.pool_max_concurrency is not None and spec.pool_max_concurrency < 1:
        raise ValueError("the pool concurrency cap must be positive")
    if spec.project_max_concurrency is not None and spec.project_max_concurrency < 1:
        raise ValueError("the project concurrency cap must be positive")


def _strict_spec_payload_of(stored_json: str | None) -> dict[str, Any] | None:
    """Return the stored strict payload when it decodes, else ``None``."""

    try:
        payload = json.loads(stored_json) if stored_json else None
    except ValueError:
        return None
    return payload if isinstance(payload, dict) and payload.get("kind") == "strict" else None


def _strict_payload_json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, separators=(",", ":"), sort_keys=True)


def _durable_dispatch_templates(row: LimitAdmissionRow) -> list[tuple[str, str, int, Decimal]]:
    """Derive ``(bucket_id, window_text, window_seconds, units)`` from the durable admission."""

    payload = _strict_spec_payload_of(row.rate_reservations_json)
    if payload is None:
        return []
    templates: list[tuple[str, str, int, Decimal]] = []
    seen: set[str] = set()
    native = payload.get("native")
    if isinstance(native, dict):
        raw_native = native.get("rate_reservations")
        for res in _load_reservations(raw_native if isinstance(raw_native, str) else None):
            if res.bucket_id not in seen:
                seen.add(res.bucket_id)
                templates.append(
                    (res.bucket_id, res.window.value, _WINDOW_SECONDS[res.window], res.units)
                )
    parsed_units = _decimal(str(payload.get("units_per_attempt", "1")))
    units = Decimal("1") if parsed_units is None else parsed_units
    for item in payload.get("windows", []):
        if not isinstance(item, dict):
            continue
        bucket_id, raw_secs = item.get("bucket_id"), item.get("window_seconds")
        if (
            isinstance(bucket_id, str)
            and bucket_id
            and bucket_id not in seen
            and isinstance(raw_secs, int)
            and not isinstance(raw_secs, bool)
        ):
            seen.add(bucket_id)
            secs = max(1, raw_secs)
            templates.append((bucket_id, str(secs), secs, units))
    return templates


def _admission_dispatch_attribution(row: LimitAdmissionRow) -> dict[str, Any]:
    """Return attribution columns copied from a durable admission row."""

    return {
        "project_id": row.project_id,
        "credential_id": row.credential_id,
        "binding_id": row.binding_id,
        "upstream_pool_id": row.upstream_pool_id,
        "request_id": row.request_id,
        "actor_type": row.actor_type,
        "actor_id": row.actor_id,
    }


_RateWindowKeys = frozenset[tuple[str, str, str | None]]
_Identity = tuple[str | None, ...]


class _StoredObligation(NamedTuple):
    """The native funds/rate obligation one stored attempt holds, amounts still raw."""

    pool_id: object
    reserved_crd: str | None
    reserved_native: str | None
    actor: tuple[object, object]
    windows: _RateWindowKeys


def _rate_window_keys(reservations: Iterable[RateReservation]) -> _RateWindowKeys:
    """Return the order-free (bucket, window, units) set of rate reservations."""

    return frozenset(
        (item.bucket_id, item.window.value, _text(item.units)) for item in reservations
    )


def _stored_identity(stored: LimitAdmissionRow) -> _Identity:
    """Return who and what one stored attempt reserved: rail plus attribution."""

    return (
        stored.provider,
        stored.operation,
        stored.auth_mode,
        stored.project_id,
        stored.credential_id,
        stored.binding_id,
        stored.upstream_pool_id,
        stored.request_id,
    )


def _admission_identity(admission: LimitAdmission) -> _Identity:
    """Return the stored-column form of one admission's rail and attribution."""

    return (
        admission.provider,
        admission.operation.value,
        admission.auth_mode.value,
        _optional_text(admission.project_id),
        _optional_text(admission.credential_id),
        _optional_text(admission.binding_id),
        _optional_text(admission.upstream_pool_id),
        admission.request_id,
    )


def _spec_identity(
    *, provider: str, operation: LimitOperation, auth_mode: AuthMode, spec: StrictAttemptSpec
) -> _Identity:
    """Return the stored-column form of one strict attempt's rail and attribution."""

    return (
        provider,
        operation.value,
        auth_mode.value,
        str(spec.project_id),
        str(spec.credential_id),
        str(spec.binding_id),
        _optional_text(spec.pool_id),
        spec.request_id,
    )


def _stored_obligation(
    *,
    pool_id: object,
    reserved_crd: str | None,
    reserved_native: str | None,
    rate_reservations: str | None,
    actor_type: object,
    actor_id: object,
) -> _StoredObligation:
    """Return one stored obligation; its amounts are decoded only when compared."""

    return _StoredObligation(
        pool_id=pool_id,
        reserved_crd=reserved_crd,
        reserved_native=reserved_native,
        actor=(actor_type, actor_id),
        windows=_rate_window_keys(_load_reservations(rate_reservations)),
    )


def _obligation_matches(stored: _StoredObligation, admission: LimitAdmission) -> bool:
    """Return whether a stored obligation is the one an admission asks for.

    The fields are compared in order: pool, credits, native amount, actor,
    rate windows. The first mismatch decides, so a malformed stored amount
    behind an earlier mismatch stays a conflict, never an exception. An
    unreadable credit amount holds no credits, as the writer stores ``0``.
    """

    return (
        stored.pool_id == admission.pool_id
        and (_decimal(stored.reserved_crd) or Decimal("0")) == admission.reserved_crd
        and _decimal(stored.reserved_native) == admission.reserved_native
        and stored.actor == _actor_values(admission.actor_type, admission.actor_id)
        and stored.windows == _rate_window_keys(admission.rate_reservations)
    )


def _rails_replay_matches(stored: LimitAdmissionRow, admission: LimitAdmission) -> bool:
    """Return whether a replaying rails admission is the stored reservation.

    Same attempt ID, same identity (provider, operation, auth rail,
    attribution), same reservation amounts, and same rate windows; anything
    else is an unrelated duplicate that must never skip its own checks.
    """

    if _strict_spec_payload_of(stored.rate_reservations_json) is not None:
        return False
    if _stored_identity(stored) != _admission_identity(admission):
        return False
    stored_obligation = _stored_obligation(
        pool_id=stored.pool_id,
        reserved_crd=stored.reserved_crd_text,
        reserved_native=stored.reserved_native_text,
        rate_reservations=stored.rate_reservations_json,
        actor_type=stored.actor_type,
        actor_id=stored.actor_id,
    )
    return _obligation_matches(stored_obligation, admission)


def _replay_conflict_denial(admission: LimitAdmission) -> LimitDeniedError:
    """Build the typed denial for a mismatched replay of one attempt ID."""

    return LimitDeniedError(
        ProviderError(
            provider=admission.provider,
            code=LOCAL_RATE_DENIAL_CODE,
            message="a reservation replay cannot grant dispatchable capacity",
            retryable=False,
            status_code=429,
            details={
                "origin": "local",
                "refusal": "rate",
                "reasons": ["attempt_identity_conflict"],
            },
        ),
        refusal="rate",
        reasons=["attempt_identity_conflict"],
    )


def _strict_replay(
    stored: LimitAdmissionRow,
    *,
    provider: str,
    operation: LimitOperation,
    auth_mode: AuthMode,
    spec: StrictAttemptSpec,
    now: datetime,
    admission: LimitAdmission | None = None,
) -> StrictReservation | LimitDeniedError:
    """Return the usable replay outcome of one strict attempt, or the denial."""

    if stored.state != "reserved":
        return _strict_replay_denial(stored, reason="attempt_already_settled")
    incoming = _spec_identity(
        provider=provider, operation=operation, auth_mode=auth_mode, spec=spec
    )
    if _stored_identity(stored) != incoming:
        return _strict_replay_denial(stored, reason="attempt_identity_conflict")
    if not (
        _strict_spec_matches(stored.rate_reservations_json, spec)
        and _strict_native_matches(stored.rate_reservations_json, admission)
    ):
        return _strict_replay_denial(stored, reason="attempt_spec_conflict")
    # The identity check above proves the stored upstream pool is spec.pool_id.
    return StrictReservation(
        attempt_id=stored.attempt_id,
        bucket_ids=tuple(window.bucket_id for window in spec.windows),
        pool_id=spec.pool_id,
        created_at=_instant(stored.created_at) or now,
        state=stored.state,
        idempotent=True,
    )


def _native_payload(admission: LimitAdmission) -> dict[str, Any]:
    """Return the native obligation summary stored on a unified attempt row."""

    actor_type, actor_id = _actor_values(admission.actor_type, admission.actor_id)
    return {
        "pool_id": admission.pool_id,
        "reserved_crd": _text(admission.reserved_crd) or "0",
        "reserved_native": _text(admission.reserved_native),
        "rate_reservations": _dump(list(admission.rate_reservations)),
        "actor_type": actor_type,
        "actor_id": actor_id,
    }


def _strict_native_matches(stored_json: str | None, admission: LimitAdmission | None) -> bool:
    """Return whether a replay's native obligation equals the stored one.

    A strict-only row carries no native obligation; a unified row must be
    replayed only with the same native reservation, so a replay can never skip
    a funds or native rate check it did not originally perform.
    """

    payload = _strict_spec_payload_of(stored_json)
    if payload is None:
        return False
    native = payload.get("native")
    if admission is None:
        return native is None
    if not isinstance(native, dict):
        return False
    stored = type_cast(dict[str, Any], native)
    stored_obligation = _stored_obligation(
        pool_id=stored.get("pool_id"),
        reserved_crd=type_cast(str | None, stored.get("reserved_crd")),
        reserved_native=type_cast(str | None, stored.get("reserved_native")),
        rate_reservations=type_cast(str | None, stored.get("rate_reservations")),
        actor_type=stored.get("actor_type"),
        actor_id=stored.get("actor_id"),
    )
    return _obligation_matches(stored_obligation, admission)


def _strict_replay_denial(stored: LimitAdmissionRow | None, *, reason: str) -> LimitDeniedError:
    """Build the typed denial for an unusable replay of one attempt ID."""

    label = (
        f"pool:{stored.upstream_pool_id}"
        if stored is not None and stored.upstream_pool_id
        else f"project:{stored.project_id}"
        if stored is not None
        else "attempt"
    )
    error: LimitDeniedError = LimitDeniedError(
        ProviderError(
            provider=label,
            code=LOCAL_RATE_DENIAL_CODE,
            message="a reservation replay cannot grant dispatchable capacity",
            retryable=False,
            status_code=429,
            details={"origin": "local", "refusal": "rate", "reasons": [reason]},
        ),
        refusal="rate",
        reasons=[reason],
    )
    return error


def _strict_admission(
    *,
    attempt_id: str,
    provider: str,
    operation: LimitOperation,
    auth_mode: AuthMode,
    spec: StrictAttemptSpec,
    created_at: datetime,
) -> LimitAdmission:
    """Build the strict admission contract row of one attempt.

    The strict reservation holds no native funds and no credit units: its
    debit is the window units written in the same transaction, and the
    ``strict`` admission row exists so attempt idempotency and in-flight
    concurrency have one durable record.
    """

    return LimitAdmission(
        attempt_id=attempt_id,
        provider=provider,
        operation=operation,
        auth_mode=auth_mode,
        pool_id=None,
        reserved_crd=Decimal("0"),
        reserved_native=None,
        state="reserved",
        created_at=created_at,
        expires_at=created_at + timedelta(seconds=max(1, spec.lease_seconds)),
        rate_reservations=[],
        local_only=False,
        project_id=spec.project_id,
        credential_id=spec.credential_id,
        binding_id=spec.binding_id,
        upstream_pool_id=spec.pool_id,
        request_id=spec.request_id,
        actor_type=spec.actor_type,
        actor_id=spec.actor_id,
    )


def _strict_reservation_time(passed: datetime | None, now: datetime) -> datetime:
    """Return the authoritative reservation instant of one strict attempt.

    The post-lock clock is authoritative, so the commit order is the time
    order; a caller-supplied stamp only guards against rollback and can never
    pull the stamp behind the wall clock.
    """

    return passed if passed is not None and passed > now else now


def _strict_provider_label(spec: StrictAttemptSpec) -> str:
    """Return the denial-facing provider label of one strict attempt."""

    return f"pool:{spec.pool_id}" if spec.pool_id is not None else f"project:{spec.project_id}"


def _strict_concurrency_denial(spec: StrictAttemptSpec, bucket: str) -> LimitDeniedError:
    return LimitDeniedError(
        ProviderError(
            provider=_strict_provider_label(spec),
            code=LOCAL_RATE_DENIAL_CODE,
            message="local concurrency cap is full; vendor call skipped",
            retryable=True,
            status_code=429,
            details={
                "origin": "local",
                "refusal": "rate",
                "reasons": [bucket],
            },
        ),
        refusal="rate",
        reasons=[bucket],
    )


async def _open_reserved_count(
    session: AsyncSession, pool_id: UUID | None, *, project_id: UUID | None
) -> int:
    """Count the still-``reserved`` strict reservations of one pool (or project) scope.

    Only strict reservations consume strict concurrency: the sibling rails
    admission of the same attempt is separate funds/rate capacity, so counting
    it here would deny the first attempt with its own row. Strict rows carry
    the ``{"kind": "strict", ...}`` payload; rails rows carry a reservation
    list and never match. Expiry does not free a slot: an unsettled
    reservation cannot prove the upstream call never happened, so only a
    settlement or an explicit release ends its hold (the execution authority's
    recovery reclaims uncertain attempts).
    """

    if pool_id is None and project_id is None:
        return 0
    statement = (
        select(func.count())
        .select_from(LimitAdmissionRow)
        .where(
            (
                (LimitAdmissionRow.state == "reserved")
                & (
                    func.coalesce(
                        func.json_extract(
                            LimitAdmissionRow.rate_reservations_json, "$.dispatch_completed"
                        ),
                        0,
                    )
                    == 0
                )
            )
            | (
                (LimitAdmissionRow.state == "finalized")
                & (
                    func.json_extract(LimitAdmissionRow.rate_reservations_json, "$.outcome")
                    == "uncertain"
                )
            ),
            func.json_extract(LimitAdmissionRow.rate_reservations_json, "$.kind") == "strict",
        )
    )
    if project_id is None:
        statement = statement.where(LimitAdmissionRow.upstream_pool_id == str(pool_id))
    else:
        statement = statement.where(LimitAdmissionRow.project_id == str(project_id))
        if pool_id is not None:
            statement = statement.where(LimitAdmissionRow.upstream_pool_id == str(pool_id))
    total = (await session.execute(statement)).scalar_one()
    return int(total or 0)
