"""Execution capacity: pool rate windows, allocation scope, and attempt reservations.

The execution service reads each upstream pool's declared rate constraints
into enforceable strict windows and pins the vault-pool scope of a project
allocation, so a dispatch can fail closed when either changes while queued.
The reservation wrappers here carry one attempt's combined capacity (native
admission, strict reservation, fair-queue grant, vault-pool budget debit) and
release a reservation that provably never reached the vendor.
"""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal, cast
from uuid import UUID

from pydantic import ValidationError

from polyweb.models.contracts import (
    FetchResponse,
    ProviderError,
    SearchResponse,
    UsageOperation,
)
from polyweb.models.execution_failures import ExecutionBindingMissing, ExecutionError
from polyweb.models.provider_limits import LimitAdmission, PoolRateConstraint
from polyweb.models.providers import RateConstraint
from polyweb.persistence.limit_strict import StrictReservation
from polyweb.persistence.pools import StoredAllocation, StoredPool
from polyweb.services.execution_authority import DispatchGrant
from polyweb.services.pool_budget import actual_price, failure_price, price_micros
from polyweb.services.pool_budget import settle_actual as settle_pool_budget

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

    __slots__ = ("grant", "inner")

    def __init__(self, inner: Any, grant: DispatchGrant) -> None:
        self.inner = inner
        self.grant = grant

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

    async def settle_pool_failure(self, error: BaseException | None) -> None:
        provider_error = getattr(error, "error", None)
        if isinstance(provider_error, ProviderError) and self.record is not None:
            await self._settle_pool_price(failure_price(self.record, provider_error))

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


async def _release_capacity(reservation: Any, repository_limits: Any, limits: Any) -> None:
    """Undo a reservation that provably never reached the vendor."""

    try:
        strict = getattr(reservation, "strict", None)
        if strict is not None:
            await repository_limits.release_strict(
                attempt_id=strict.attempt_id,
                bucket_ids=tuple(getattr(strict, "bucket_ids", ())),
            )
        admission = getattr(reservation, "admission", None)
        if admission is not None and limits is not None:
            with suppress(Exception):
                await limits.release_admission(admission)
        if strict is None and admission is None:
            attempt_id = getattr(reservation, "attempt_id", None)
            if attempt_id:
                await repository_limits.release_strict(
                    attempt_id=attempt_id,
                    bucket_ids=tuple(getattr(reservation, "bucket_ids", ())),
                )
    except Exception:
        # The durable row stays open; restart treats it as uncertain rather
        # than pretending it never happened.
        return


async def _noop_settle(_outcome: str) -> None:
    """Nothing to settle when the attempt holds no strict reservation."""


async def _noop_release(_reservation: Any) -> None:
    """Nothing to release when the attempt holds no strict reservation."""
