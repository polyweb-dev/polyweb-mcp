"""Execution capacity: pool rate windows, allocation scope, and attempt reservations.

The execution service reads each upstream pool's declared rate constraints
into enforceable strict windows and pins the vault-pool scope of a project
allocation, so a dispatch can fail closed when either changes while queued.
The reservation wrappers here carry one attempt's combined capacity (native
admission, strict reservation, fair-queue grant, vault-pool budget debit) and
release a reservation that provably never reached the vendor.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal, NoReturn, cast
from uuid import UUID, uuid4

from pydantic import ValidationError

from polyweb.configuration.provider_limits import provider_limit_defaults
from polyweb.infrastructure.encrypted_store import EncryptedDbSecretStore
from polyweb.infrastructure.observability import current_observability
from polyweb.models.contracts import (
    FetchRequest,
    FetchResponse,
    ProviderError,
    SearchRequest,
    SearchResponse,
    UsageOperation,
)
from polyweb.models.credentials import CredentialOperation
from polyweb.models.execution_failures import (
    ExecutionAuthorityUnavailable,
    ExecutionBindingMissing,
    ExecutionError,
    ExecutionNotPermitted,
    ExecutionQueueExpired,
)
from polyweb.models.observability import ExecutionAttribution
from polyweb.models.provider_limits import (
    DEFAULT_ATTEMPT_LEASE_SECONDS,
    LimitAdmission,
    LimitDeniedError,
    LimitOperation,
    PoolRateConstraint,
    unpriced_ceiling_error,
)
from polyweb.models.providers import RateConstraint
from polyweb.persistence.fast_capacity import (
    BudgetReserveSpec,
    BudgetSettleSpec,
    DispatchRecordSpec,
    LegCheckSpec,
    PreDispatchOutcome,
    PreDispatchRejection,
    PreDispatchRequest,
    pre_dispatch_sync,
)
from polyweb.persistence.fast_reads import is_active_scrapecreators_key_exhaustion
from polyweb.persistence.limit_repository import LimitRepository, StrictWindowSpec
from polyweb.persistence.limit_strict import (
    AttemptReservation,
    StrictAttemptSpec,
    StrictReservation,
)
from polyweb.persistence.pools import StoredAllocation, StoredPool
from polyweb.persistence.sqlite_fast import is_unpatched_method
from polyweb.persistence.storage import SQLiteRepository
from polyweb.services.execution_authority import (
    DEFAULT_MAX_CONCURRENCY,
    DispatchGrant,
    ExecutionAuthority,
    QueuePolicy,
)
from polyweb.services.monitoring import add_queue_wait
from polyweb.services.pool_budget import actual_price, failure_price, price_micros, request_price
from polyweb.services.pool_budget import settle_actual as settle_pool_budget
from polyweb.services.provider_limits import ProviderLimitsService
from polyweb.services.scrapecreators_policy import (
    SCRAPECREATORS_PROVIDER,
    enforce_scrapecreators_dispatch_sync,
    scrapecreators_route_plan,
)
from polyweb.services.settlement import SettlementService, ensure_settlement_reserved

logger = logging.getLogger(__name__)
_WINDOW_NAMES: dict[str, int] = {"1s": 1, "1m": 60, "1h": 3600, "1d": 86400}


def _floor_limit(value: Decimal) -> int:
    """Return the conservative integer ceiling of one declared constraint limit."""

    if value < 0:
        return 0
    return int(value)


def _window_seconds(value: object) -> int | None:
    """Return one declared window as whole seconds, or ``None`` when unreadable.

    Documented windows use the catalog names (``1s``..``1d``); a numeric window
    is whole seconds. Booleans and out-of-range values are unreadable.
    """

    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        seconds = value
    elif isinstance(value, str):
        seconds = _WINDOW_NAMES.get(value, -1)
    else:
        return None
    if 1 <= seconds <= 86400:
        return seconds
    return None


def _pool_rate_windows(pool: StoredPool, operation: UsageOperation) -> list[_PoolRateWindow]:
    """Read one pool's declared rate constraints into enforceable windows.

    The documented payload is a list of rate entries. Any unreadable list,
    entry, key, kind, algorithm, window, limit, unit, or operation selector is
    refused instead of silently dropping a cap. An entry without an
    ``operations`` selector is one shared allowance across every operation;
    an entry that declares a non-empty operation list is independent and only
    applies to those operations. Entries that collapse onto the same bucket
    keep the strictest limit.
    """

    if not isinstance(pool.constraints, list):
        raise ExecutionError("the upstream pool declares unreadable rate constraints")
    windows: list[_PoolRateWindow] = []
    for entry in pool.constraints:
        window = _rate_entry_window(entry, pool.id, operation)
        if window is not None:
            windows.append(window)
    strictest: dict[str, _PoolRateWindow] = {}
    for window in windows:
        prior = strictest.get(window.bucket_id)
        if prior is None or window.limit_units < prior.limit_units:
            strictest[window.bucket_id] = window
    return [strictest[key] for key in sorted(strictest)]


def _rate_entry_window(
    entry: object, pool_id: UUID, operation: UsageOperation
) -> _PoolRateWindow | None:
    """Parse one declared rate entry, or refuse an unreadable/unknown shape."""

    try:
        if isinstance(entry, dict) and "window_seconds" in entry:
            declared = RateConstraint.model_validate(entry)
            if declared.algorithm != "rolling_window":
                raise ExecutionError("the upstream pool declares an unsupported rate algorithm")
            constraint = PoolRateConstraint(
                window=declared.window_seconds, limit=Decimal(declared.limit)
            )
        else:
            constraint = PoolRateConstraint.model_validate(entry)
    except ValidationError as error:
        raise ExecutionError("the upstream pool declares an invalid rate constraint") from error
    if constraint.operations is not None and operation.value not in constraint.operations:
        return None
    seconds = _window_seconds(constraint.window)
    if seconds is None:
        raise ExecutionError("the upstream pool declares an unreadable rate window")
    bucket_id = (
        f"pool:{pool_id}:{operation.value}:{seconds}"
        if constraint.operations is not None
        else f"pool:{pool_id}:{seconds}"
    )
    return _PoolRateWindow(
        bucket_id,
        seconds,
        _floor_limit(constraint.limit),
        constraint.unit,
    )


@dataclass(frozen=True)
class _PoolRateWindow:
    """One declared pool constraint read into an enforceable window."""

    bucket_id: str
    window_seconds: int
    limit_units: int
    declared_unit: str


@dataclass(frozen=True)
class _AllocationScope:
    """Vault-pool identity and the scope of its allocation limits."""

    key_pool_id: UUID | None
    limit_scope: str


@dataclass(frozen=True)
class _PoolPlacement:
    """One credential's active upstream pool and this project's allocation of it.

    The empty placement is an unpooled credential: no pool, allocation, or
    vault-pool scope applies.
    """

    pool: StoredPool | None = None
    allocation: StoredAllocation | None = None
    allocation_scope: _AllocationScope | None = None


def _allocation_scope(allocation: StoredAllocation) -> _AllocationScope:
    if allocation.limit_scope not in ("pool", "operation"):
        raise ExecutionBindingMissing("the project allocation changed before dispatch")
    if allocation.limit_scope == "pool" and allocation.key_pool_id is None:
        raise ExecutionBindingMissing("the shared allocation has no vault pool")
    return _AllocationScope(
        key_pool_id=allocation.key_pool_id,
        limit_scope=allocation.limit_scope,
    )


def _check_allocation_scope(
    allocation: StoredAllocation | None, expected: _AllocationScope | None
) -> None:
    current = None if allocation is None else _allocation_scope(allocation)
    if current != expected:
        raise ExecutionBindingMissing("the provider configuration changed before dispatch")


@dataclass(frozen=True)
class _AttemptCapacity:
    """One dispatch's combined capacity reservation and its terminal hooks."""

    attempt_id: str
    admission: LimitAdmission | None
    strict: StrictReservation | None
    repository_limits: Any

    async def complete_dispatch(self) -> None:
        """Release this send's concurrency after a known upstream response."""
        await self.repository_limits.complete_dispatch(self.attempt_id)

    async def settle(self, outcome: str) -> None:
        """Settle the strict window debit; a native admission finalizes first."""

        if self.strict is not None:
            await self.repository_limits.settle_strict(
                attempt_id=self.strict.attempt_id,
                outcome=cast(Literal["completed", "failed", "uncertain"], outcome),
            )


class _GrantedReservation:
    """One reservation that also owns its fair-queue grant lifetime."""

    __slots__ = ("dispatch_project_id", "grant", "inner")

    def __init__(
        self, inner: Any, grant: DispatchGrant, *, dispatch_project_id: UUID | None = None
    ) -> None:
        self.inner = inner
        self.grant = grant
        self.dispatch_project_id = dispatch_project_id

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    def finish(self) -> None:
        """Release the queue's in-flight slot after the send settles."""

        self.grant.finish()


class _BudgetReservation:
    """Associate an unsent refund with its underlying capacity reservation."""

    def __init__(
        self,
        inner: Any,
        pool_id: UUID,
        cost: int,
        window: str,
        *,
        record: Any = None,
        repository: Any = None,
    ) -> None:
        self.inner = inner
        self.pool_id = pool_id
        self.cost = cost
        self.window = window
        self.refunded = False
        self.record = record
        self.repository = repository
        self.settled = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    async def settle_pool_actual(self, response: SearchResponse | FetchResponse) -> None:
        if self.record is not None:
            await self._settle_pool_price(actual_price(self.record, response))

    async def settle_pool_failure(
        self, error: BaseException | None, *, refused: bool = False
    ) -> None:
        """Settle a failed send; ``refused`` means the vendor proved zero charge."""
        provider_error = getattr(error, "error", None)
        if isinstance(provider_error, ProviderError) and self.record is not None:
            if provider_error.provider == SCRAPECREATORS_PROVIDER and (
                provider_error.details.get("billing_gap") in {"missing", "malformed"}
                or provider_error.details.get("dispatch_phase") == "post_send"
            ):
                return
            price = failure_price(self.record, provider_error)
            if price is None and refused:
                # A proven-free vendor refusal (4xx, or ScrapeCreators 5xx/pre_send)
                # is not billed, so the held USD estimate is returned in full.
                price = Decimal(0)
            await self._settle_pool_price(price)

    async def _settle_pool_price(self, price: Decimal | None) -> None:
        if self.settled or self.refunded or self.record is None:
            return
        if price is None:
            return
        async with self.repository.session() as session:
            await settle_pool_budget(
                session, self.pool_id, self.cost, price_micros(price), window_start=self.window
            )
            await session.commit()
        self.settled = True


def _attempt_id(reservation: Any) -> str:
    """Return the attempt identity of a native or strict reservation."""

    if reservation is None:
        return ""
    strict = getattr(reservation, "strict", None)
    return str(
        getattr(reservation, "attempt_id", None) or getattr(strict, "attempt_id", None) or ""
    )


async def _release_strict_reservation(repository_limits: Any, reservation: Any) -> None:
    """Release one strict reservation, forwarding ``dispatch_id`` for child dispatches."""

    kwargs: dict[str, Any] = {
        "attempt_id": reservation.attempt_id,
        "bucket_ids": tuple(getattr(reservation, "bucket_ids", ())),
    }
    dispatch_id = getattr(reservation, "dispatch_id", None)
    if dispatch_id is not None:
        kwargs["dispatch_id"] = dispatch_id
    await repository_limits.release_strict(**kwargs)


async def _release_capacity(reservation: Any, repository_limits: Any, limits: Any) -> None:
    """Undo a reservation that provably never reached the vendor."""

    try:
        strict = getattr(reservation, "strict", None)
        if strict is not None:
            await _release_strict_reservation(repository_limits, strict)
        admission = getattr(reservation, "admission", None)
        if admission is not None and limits is not None:
            with suppress(Exception):
                await limits.release_admission(admission)
        if strict is None and admission is None:
            attempt_id = getattr(reservation, "attempt_id", None)
            if attempt_id:
                await _release_strict_reservation(repository_limits, reservation)
    except Exception:
        # The durable row stays open; restart treats it as uncertain rather
        # than pretending it never happened.
        return


async def record_slow_scrapecreators_settlement(
    repository: SQLiteRepository,
    *,
    reservation: Any,
    request: Any,
    limits: Any,
) -> None:
    """Persist durable ``reserved`` settlement metadata on the slow dispatch path."""

    admission = getattr(reservation, "admission", None)
    if admission is None or admission.provider != SCRAPECREATORS_PROVIDER:
        return
    await ensure_settlement_reserved(
        repository, limits, admission, request=request, reservation=reservation
    )


async def release_scrapecreators_settlement(
    repository: SQLiteRepository, reservation: Any, *, reason: str = "unsent_release"
) -> None:
    """Mark a ScrapeCreators settlement released after an unsent local release."""

    admission = getattr(reservation, "admission", None)
    if admission is None or admission.provider != SCRAPECREATORS_PROVIDER:
        return
    with suppress(Exception):
        await SettlementService(repository).record_released(
            attempt_id=admission.attempt_id,
            evidence_source="local",
            reason=reason,
        )


async def require_priced_if_vault_pool_capped(
    repository: SQLiteRepository,
    *,
    key_pool_id: UUID,
    provider: str,
    operation: LimitOperation,
) -> None:
    """Fail closed when ScrapeCreators has no USD price against a finite vault USD budget."""

    from sqlalchemy import text as sa_text

    async with repository.session() as session:
        row = (
            await session.execute(
                sa_text("SELECT budget_limit FROM key_pools WHERE id = :pool"),
                {"pool": str(key_pool_id)},
            )
        ).first()
    if row is not None and row[0] is not None:
        raise unpriced_ceiling_error(provider, operation)


async def read_scrapecreators_leg_quota(
    repository: SQLiteRepository,
    *,
    credential_id: UUID,
    credential_generation: int,
    pool_id: UUID | None,
) -> Any:
    """Return active per-key 402 exhaustion before falling back to shared team pool quota."""

    key_quota = await repository.latest_quota(
        SCRAPECREATORS_PROVIDER, credential_id=credential_id, pool_id=None
    )
    if key_quota is not None:
        if is_active_scrapecreators_key_exhaustion(key_quota, credential_generation):
            return key_quota
        if pool_id is None and key_quota.metadata.get("scope") == "key":
            return None
    return await repository.latest_quota(
        SCRAPECREATORS_PROVIDER, credential_id=credential_id, pool_id=pool_id
    )


async def _noop_settle(_outcome: str) -> None:
    """Nothing to settle when the attempt holds no strict reservation."""


async def _noop_release(_reservation: Any) -> None:
    """Nothing to release when the attempt holds no strict reservation."""


def _budget_reservation_of(reservation: Any) -> _BudgetReservation | None:
    inner = reservation.inner if isinstance(reservation, _GrantedReservation) else reservation
    return inner if isinstance(inner, _BudgetReservation) else None


def actual_budget_settle_spec(
    reservation: Any, response: SearchResponse | FetchResponse
) -> BudgetSettleSpec | None:
    """Build a single-hop budget settlement spec when the reservation tracks vault-pool spend."""

    budget = _budget_reservation_of(reservation)
    if budget is None or budget.settled or budget.refunded or budget.record is None:
        return None
    price = actual_price(budget.record, response)
    if price is None:
        return None
    return BudgetSettleSpec(
        key_pool_id=budget.pool_id,
        reserved_micros=budget.cost,
        actual_micros=price_micros(price),
        window_start=budget.window,
    )


def mark_budget_settled(reservation: Any) -> None:
    """Mark an embedded vault-pool budget reservation settled after a fast commit."""

    budget = _budget_reservation_of(reservation)
    if budget is not None:
        budget.settled = True


def _wrap_fast_reservation(
    *,
    attempt_id: str,
    outcome: PreDispatchOutcome,
    spec: StrictAttemptSpec | None,
    supports_native: bool,
    repository_limits: Any,
    budget_pool_id: UUID | None,
    budget_cost: int,
    budget_record: Any,
    repository: Any,
    grant: DispatchGrant | None,
    dispatch_project_id: UUID | None,
) -> Any:
    """Wrap a :func:`pre_dispatch_sync` outcome in the exact execution reservation types."""

    strict_res: StrictReservation | None = None
    if spec is not None and outcome.created_at is not None:
        strict_res = StrictReservation(
            attempt_id=attempt_id,
            bucket_ids=tuple(window.bucket_id for window in spec.windows),
            pool_id=spec.pool_id,
            created_at=outcome.created_at,
            state="reserved",
            complete_dispatch=repository_limits._dispatch_completion(attempt_id),
            charge_next_dispatch=(
                None
                if outcome.admission is not None
                else repository_limits._dispatch_charger(attempt_id=attempt_id, spec=spec)
            ),
        )
    if supports_native:
        reservation: Any = AttemptReservation(
            attempt_id=attempt_id,
            admission=outcome.admission,
            strict=strict_res,
        )
    elif strict_res is not None:
        reservation = _AttemptCapacity(
            attempt_id=attempt_id,
            admission=None,
            strict=strict_res,
            repository_limits=repository_limits,
        )
    else:
        reservation = None
    if budget_pool_id is not None and budget_cost > 0 and outcome.budget_window is not None:
        reservation = _BudgetReservation(
            reservation,
            budget_pool_id,
            budget_cost,
            outcome.budget_window,
            record=budget_record,
            repository=repository,
        )
    if grant is not None:
        return _GrantedReservation(reservation, grant, dispatch_project_id=dispatch_project_id)
    return reservation


def _raise_pre_dispatch_rejection(
    rej: PreDispatchRejection, *, pool_id: UUID | None, authority: Any
) -> NoReturn:
    """Translate a persistence :class:`PreDispatchRejection` into the domain failure."""

    if rej.kind == "not_permitted":
        raise ExecutionNotPermitted(rej.message) from None
    if rej.kind == "binding_missing":
        raise ExecutionBindingMissing(rej.message) from None
    if rej.kind == "queue_expired":
        raise ExecutionQueueExpired(rej.message) from None
    if rej.kind == "fenced" and pool_id is not None and authority is not None:
        authority.evict_fence(pool_id)
    raise ExecutionAuthorityUnavailable(rej.message) from None


def can_fast_dispatch(seam: Any) -> bool:
    """Return whether single-hop atomic pre-dispatch can run without bypassing spies."""

    repo = seam._service._repository
    repo_limits = seam._repository_limits
    return (
        repo.fast is not None
        and repo_limits.fast is not None
        and is_unpatched_method(repo, "session", SQLiteRepository)
        and is_unpatched_method(
            seam._service._secret_store, "get_in_session", EncryptedDbSecretStore
        )
        and is_unpatched_method(repo_limits, "reserve_attempt", LimitRepository)
        and is_unpatched_method(repo_limits, "reserve_strict", LimitRepository)
        and (
            not seam._supports_native
            or (
                seam._limits is not None
                and is_unpatched_method(seam._limits, "admit_attempt", ProviderLimitsService)
            )
        )
        and (
            seam._authority is None
            or is_unpatched_method(seam._authority, "record_dispatch", ExecutionAuthority)
        )
        and is_unpatched_method(seam, "_commit_budget", type(seam))
        and is_unpatched_method(seam, "_record_dispatch", type(seam))
    )


def _budget_inputs_for(
    seam: Any, current: Any, *, price_lookup: Any = request_price
) -> tuple[UUID | None, int | None, Any]:
    scope = current.allocation_scope
    if scope is None or scope.key_pool_id is None:
        return None, 0, None
    records = seam._limits.records if seam._limits is not None else provider_limit_defaults()
    record = next(
        (
            item
            for item in records
            if item.provider == current.provider
            and item.operation == seam._rails_context.operation
            and item.auth_mode == seam._auth_mode
        ),
        None,
    )
    price = None if record is None else price_lookup(record, seam._request)
    if price is None:
        if current.provider == SCRAPECREATORS_PROVIDER:
            return scope.key_pool_id, None, record
        return None, 0, None
    if price == 0:
        return None, 0, None
    return scope.key_pool_id, price_micros(price), record


async def _fast_dispatch_spec_for(seam: Any, current: Any) -> DispatchRecordSpec | None:
    if seam._pool_id is None or seam._authority is None:
        return None
    await seam._authority.ensure_borrowed(seam._pool_id)
    fence = seam._authority.held_fence(seam._pool_id)
    if fence is None:
        raise ExecutionAuthorityUnavailable("the execution authority holds no live lease")
    return DispatchRecordSpec(
        authority_key=fence[0],
        ledger_key=fence[1],
        fencing_token=fence[2],
        request_id=(current_observability().current_trace_id() or seam._attribution.project_id.hex),
        project_id=seam._attribution.project_id,
        pool_id=seam._pool_id,
        operation=CredentialOperation(seam._operation.value),
        actor_type=seam._attribution.actor_type,
        actor_id=seam._attribution.actor_id,
        credential_id=current.credential.credential_id,
        binding_id=current.binding.id,
    )


async def _release_cancelled_fast_reservation(
    seam: Any,
    reservation: Any,
    attempt_id: str,
    dispatch_spec: DispatchRecordSpec | None,
) -> None:
    """Undo a committed fast pre-dispatch reservation and resolve its authority dispatch."""

    try:
        await seam.release(reservation)
    finally:
        if dispatch_spec is not None and seam._authority is not None:
            if is_unpatched_method(seam._authority, "resolve_dispatch", ExecutionAuthority):
                await seam._authority._resolve_dispatch_now(
                    project_id=dispatch_spec.project_id,
                    attempt_id=attempt_id,
                    outcome="failed",
                )
            else:
                await seam.resolve_dispatch(attempt_id, "failed")


async def _cleanup_cancelled_fast_dispatch(
    task: asyncio.Task[PreDispatchOutcome],
    *,
    seam: Any,
    attempt_id: str,
    spec: StrictAttemptSpec | None,
    budget_pool_id: UUID | None,
    budget_cost: int,
    budget_record: Any,
    dispatch_spec: DispatchRecordSpec | None,
) -> None:
    """Wait for an in-flight fast pre-dispatch write and release everything if it committed."""

    try:
        outcome = await task
    except (PreDispatchRejection, sqlite3.Error, LimitDeniedError, asyncio.CancelledError):
        return
    except Exception:
        logger.exception("Cancelled fast pre-dispatch failed before commit")
        return
    if outcome.config_drift or outcome.denial is not None:
        return
    reservation = _wrap_fast_reservation(
        attempt_id=attempt_id,
        outcome=outcome,
        spec=spec,
        supports_native=seam._supports_native,
        repository_limits=seam._repository_limits,
        budget_pool_id=budget_pool_id,
        budget_cost=budget_cost,
        budget_record=budget_record,
        repository=seam._service._repository,
        grant=None,
        dispatch_project_id=seam._attribution.project_id if seam._pool_id is not None else None,
    )
    if reservation is None:
        return
    try:
        await asyncio.shield(
            _release_cancelled_fast_reservation(seam, reservation, attempt_id, dispatch_spec)
        )
    except Exception:
        logger.exception("Could not release a cancelled fast pre-dispatch reservation")


def _build_scrapecreators_policy_hook(seam: Any, current: Any) -> tuple[str | None, Any]:
    if current.provider != SCRAPECREATORS_PROVIDER:
        return None, None
    sc_plan = scrapecreators_route_plan(seam._request)
    op_limit = LimitOperation(seam._operation.value)
    account_id = seam._service._account_id

    def _check_sc_policy(conn: sqlite3.Connection) -> None:
        enforce_scrapecreators_dispatch_sync(
            conn,
            account_id=account_id,
            project_id=current.context.project_id,
            credential_id=current.credential.credential_id,
            request=seam._request,
            plan=sc_plan,
            operation=op_limit,
        )

    return sc_plan.route_id, _check_sc_policy


async def verify_live_credential(
    credentials: Any,
    session: Any,
    context: Any,
    leg: Any,
    operation: CredentialOperation,
) -> UUID:
    """Recheck the leg's credential identity, generation, and material; return its id."""

    usable = await credentials.usable_credential_in_session(
        session,
        project_id=context.project_id,
        credential_id=leg.credential.credential_id,
        operation=operation,
        project_verified_in_session=True,
    )
    if usable is None or usable.generation != leg.credential.generation:
        raise ExecutionBindingMissing("the credential is no longer usable for this attempt")
    material = await credentials.resolve_material_in_session(
        session,
        context,
        usable.id,
        operation=operation,
        expected_generation=usable.generation,
        usable=usable,
    )
    if (
        material is None
        or material.generation != leg.credential.generation
        or material.token_generation != leg.credential.token_generation
        or material.secret.get_secret_value() != leg.credential.secret.get_secret_value()
    ):
        raise ExecutionBindingMissing("the credential material changed before dispatch")
    return cast(UUID, usable.id)


async def refresh_project_cap(session: Any, authority: Any, project_id: UUID) -> None:
    """Push the project's current strictest concurrency cap to the authority."""

    from polyweb.persistence.pools import PoolAllocationRepository

    project_allocations = await PoolAllocationRepository(session).list_for_project(
        project_id=project_id
    )
    caps = [
        allocation.max_concurrency
        for allocation in project_allocations
        if allocation.max_concurrency is not None
    ]
    if authority is not None:
        authority.update_project_cap(project_id, min(caps) if caps else None)


async def verify_live_pool_placement(
    session: Any,
    *,
    account_id: UUID,
    context: Any,
    leg: Any,
    operation: CredentialOperation,
    credential_id: UUID,
) -> None:
    """Recheck the credential's pool link, the pool row, and the project allocation."""

    from polyweb.models.schema_enums import PoolStatus
    from polyweb.persistence.pools import PoolAllocationRepository, UpstreamPoolRepository

    pools = UpstreamPoolRepository(session)
    link = await pools.pool_for_credential(credential_id=credential_id, operation=operation)
    if leg.pool is None:
        if link is not None:
            raise ExecutionBindingMissing("the provider configuration changed before dispatch")
        return
    if link is None or link.pool_id != leg.pool.id:
        raise ExecutionBindingMissing("the provider configuration changed before dispatch")
    pool = await pools.get_pool(account_id=account_id, pool_id=leg.pool.id)
    if pool is None or pool.status is not PoolStatus.ACTIVE or pool != leg.pool:
        raise ExecutionBindingMissing("the provider configuration changed before dispatch")
    allocation = await PoolAllocationRepository(session).get(
        project_id=context.project_id,
        pool_id=leg.pool.id,
        operation=operation,
    )
    if allocation != leg.allocation:
        raise ExecutionBindingMissing("the provider configuration changed before dispatch")
    _check_allocation_scope(allocation, leg.allocation_scope)


async def try_fast_dispatch(
    seam: Any,
    current: Any,
    grant: DispatchGrant | None,
    *,
    action: Any,
    price_lookup: Any = request_price,
) -> tuple[bool, Any]:
    """Attempt one-commit pre-dispatch; returns ``(handled, reservation)``."""

    service = seam._service
    assert service._repository.fast is not None
    if not service._leg_allows(current, seam._request, seam._operation):
        raise ExecutionBindingMissing("the provider configuration changed before dispatch")
    expected_config_raw = current.config_raw
    if expected_config_raw is None:
        return False, None
    dispatch_spec = await _fast_dispatch_spec_for(seam, current)
    spec = service._strict_spec(current, seam._request, seam._operation, seam._attribution)
    attempt_id = uuid4().hex
    attempt_context = service._rails_context(
        current, seam._request, seam._operation, seam._attribution, attempt_id=attempt_id
    )
    native_spec = (
        seam._limits.build_native_capacity_spec(attempt_context)
        if seam._supports_native and seam._limits is not None
        else None
    )
    budget_pool_id, budget_cost, budget_record = _budget_inputs_for(
        seam, current, price_lookup=price_lookup
    )
    dispatch_clock = (
        seam._authority.clock_now if seam._authority is not None else lambda: datetime.now(UTC)
    )
    sc_route_id, policy_check = _build_scrapecreators_policy_hook(seam, current)
    req = PreDispatchRequest(
        attempt_id=attempt_id,
        provider=current.provider,
        operation=LimitOperation(seam._operation.value),
        auth_mode=native_spec.auth_mode if native_spec is not None else seam._auth_mode,
        leg_check=LegCheckSpec(
            account_id=service._account_id,
            context=current.context,
            expected_attribution=seam._attribution,
            binding=current.binding,
            operation=CredentialOperation(seam._operation.value),
            provider=current.provider,
            credential_id=current.credential.credential_id,
            expected_generation=current.credential.generation,
            expected_auth_mode=current.credential.auth_mode,
            expected_token_generation=current.credential.token_generation,
            expected_secret=current.credential.secret.get_secret_value(),
            expected_pool=current.pool,
            expected_allocation=current.allocation,
            expected_config_raw=expected_config_raw,
            decide_allowed=lambda live: (
                service._authorization.decide_in_context(live, action=action).allowed
            ),
            decrypt_slot=service._secret_store.decrypt_slot_values,
            deadline_passed=lambda: service._deadline_passed(seam._deadline),
        ),
        native_spec=native_spec,
        strict_spec=spec,
        budget_spec=(
            BudgetReserveSpec(
                budget_pool_id,
                budget_cost,
                fail_closed_if_capped_and_unpriced=(current.provider == SCRAPECREATORS_PROVIDER),
            )
            if budget_pool_id is not None and (budget_cost is None or budget_cost > 0)
            else None
        ),
        dispatch_spec=dispatch_spec,
        clock=seam._limits._clock if seam._limits is not None else dispatch_clock,
        dispatch_clock=dispatch_clock,
        policy_check=policy_check,
        route_id=sc_route_id,
    )
    task = asyncio.create_task(
        service._repository.fast.write_tx(lambda conn: pre_dispatch_sync(conn, req))
    )
    try:
        outcome = await asyncio.shield(task)
    except asyncio.CancelledError:
        await _cleanup_cancelled_fast_dispatch(
            task,
            seam=seam,
            attempt_id=attempt_id,
            spec=spec,
            budget_pool_id=budget_pool_id,
            budget_cost=budget_cost or 0,
            budget_record=budget_record,
            dispatch_spec=dispatch_spec,
        )
        raise
    except PreDispatchRejection as rej:
        _raise_pre_dispatch_rejection(rej, pool_id=seam._pool_id, authority=seam._authority)
    except sqlite3.Error as error:
        raise ExecutionAuthorityUnavailable(
            "the execution authority capacity store is unavailable"
        ) from error
    if outcome.config_drift:
        return False, None
    if grant is not None:
        add_queue_wait(grant.queue_wait_ms)
    if seam._authority is not None:
        seam._authority.update_project_cap(
            current.context.project_id, outcome.refreshed_project_cap
        )
    if outcome.denial is not None:
        raise outcome.denial
    return True, _wrap_fast_reservation(
        attempt_id=attempt_id,
        outcome=outcome,
        spec=spec,
        supports_native=seam._supports_native,
        repository_limits=seam._repository_limits,
        budget_pool_id=budget_pool_id,
        budget_cost=budget_cost or 0,
        budget_record=budget_record,
        repository=service._repository,
        grant=grant,
        dispatch_project_id=seam._attribution.project_id if seam._pool_id is not None else None,
    )


def build_strict_spec(
    leg: Any,
    operation: UsageOperation,
    attribution: ExecutionAttribution,
) -> StrictAttemptSpec | None:
    """Build the strict pool/project reservation of one attempt, or ``None``."""

    windows: list[StrictWindowSpec] = []
    pool_id = leg.pool.id if leg.pool is not None else None
    allocation = leg.allocation
    if allocation is not None and allocation.base_rate is not None and pool_id is not None:
        scope = leg.allocation_scope
        if scope is not None and scope.key_pool_id is not None:
            bucket = f"key-pool:{scope.key_pool_id}"
            if scope.limit_scope == "operation":
                bucket += f":{operation.value}"
        else:
            bucket = f"project:{allocation.project_id}:{pool_id}:{operation.value}"
        ceiling = allocation.effective_max_rate
        assert ceiling is not None
        windows.append(
            StrictWindowSpec(
                bucket_id=f"{bucket}:ceiling",
                window_seconds=allocation.rate_window_seconds,
                limit_units=ceiling,
            )
        )
    if pool_id is not None and leg.pool is not None:
        for declared in _pool_rate_windows(leg.pool, operation):
            windows.append(
                StrictWindowSpec(
                    bucket_id=declared.bucket_id,
                    window_seconds=declared.window_seconds,
                    limit_units=declared.limit_units,
                )
            )
    if not windows and leg.pool is None:
        return None
    trace_id = current_observability().current_trace_id()
    return StrictAttemptSpec(
        project_id=attribution.project_id,
        credential_id=leg.credential.credential_id,
        binding_id=leg.binding.id,
        pool_id=pool_id,
        request_id=trace_id,
        windows=tuple(windows),
        pool_max_concurrency=(
            DEFAULT_MAX_CONCURRENCY if leg.pool is None else leg.pool.max_concurrency
        )
        or DEFAULT_MAX_CONCURRENCY,
        project_max_concurrency=(
            DEFAULT_MAX_CONCURRENCY
            if leg.allocation is None or leg.allocation.max_concurrency is None
            else leg.allocation.max_concurrency
        ),
        units_per_attempt=Decimal("1"),
        lease_seconds=DEFAULT_ATTEMPT_LEASE_SECONDS,
        actor_type=attribution.actor_type,
        actor_id=attribution.actor_id,
    )


def build_queue_policy(
    leg: Any,
    request: SearchRequest | FetchRequest,
    operation: UsageOperation,
    attribution: ExecutionAttribution,
    *,
    deadline: float | None,
    gate: Any,
    not_before: float | None,
) -> QueuePolicy:
    """Describe one attempt's queue bounds and fairness entitlement."""

    allocation = leg.allocation
    payload_bytes = (
        gate.payload_bytes
        if gate is not None and gate.payload_bytes is not None
        else len(request.model_dump_json().encode("utf-8"))
    )
    return QueuePolicy(
        provider=leg.provider,
        project_id=attribution.project_id,
        operation=CredentialOperation(operation.value),
        weight=1 if allocation is None else max(1, allocation.weight),
        base_rate=0 if allocation is None else max(0, allocation.base_rate or 0),
        rate_window_seconds=3600 if allocation is None else allocation.rate_window_seconds,
        max_rate=None if allocation is None else allocation.max_rate,
        borrow_enabled=False if allocation is None else allocation.borrow_enabled,
        best_effort=False if allocation is None else allocation.best_effort,
        max_concurrency=None if allocation is None else allocation.max_concurrency,
        max_queued_requests=None if allocation is None else allocation.max_queued_requests,
        max_queued_bytes=None if allocation is None else allocation.max_queued_bytes,
        max_queue_wait_ms=None if allocation is None else allocation.max_queue_wait_ms,
        pool_max_concurrency=None if leg.pool is None else leg.pool.max_concurrency,
        pool_max_queued_requests=None if leg.pool is None else leg.pool.max_queued_requests,
        project_max_concurrency=leg.project_max_concurrency,
        payload_bytes=payload_bytes,
        deadline=deadline,
        admitted_at=None if gate is None else gate.started_at,
        not_before=not_before,
        on_admitted=(None if gate is None or gate.released else gate.release),
        admission_key=None if gate is None else gate.admission_key,
    )
