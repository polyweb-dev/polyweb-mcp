"""Unit tests for materialized allocation rate admission."""

import asyncio
import time
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest

from polyweb.infrastructure.encrypted_store import EncryptedDbSecretStore
from polyweb.models.contracts import UsageOperation
from polyweb.models.credentials import CredentialOperation
from polyweb.models.execution_failures import ExecutionBindingMissing, ExecutionQueueExpired
from polyweb.models.provider_limits import LimitDeniedError, LimitOperation
from polyweb.persistence.limit_repository import _strict_capacity_check
from polyweb.persistence.pools import StoredAllocation
from polyweb.persistence.storage import SQLiteRepository
from polyweb.services.execution import (
    _ADMISSION_GATE,
    ExecutionService,
    _allocation_scope,
    _AllocationScope,
    _check_allocation_scope,
)
from polyweb.services.execution_authority import ExecutionAuthority
from tests.fixtures.execution import test_attribution


def _allocation(base_rate: int | None) -> StoredAllocation:
    return StoredAllocation(
        project_id=uuid4(),
        pool_id=uuid4(),
        operation=CredentialOperation.SEARCH,
        base_rate=base_rate,
        rate_window_seconds=60,
        borrow_enabled=False,
        max_rate=None,
        weight=1,
        best_effort=False,
        max_concurrency=None,
        max_queued_requests=None,
        max_queued_bytes=None,
        max_queue_wait_ms=None,
        granted_by=uuid4(),
        version=1,
    )


def _spec(allocation: StoredAllocation, scope: _AllocationScope, operation: UsageOperation):
    leg = SimpleNamespace(
        allocation=allocation,
        allocation_scope=scope,
        pool=SimpleNamespace(id=allocation.pool_id, constraints=[], max_concurrency=None),
        credential=SimpleNamespace(credential_id=uuid4()),
        binding=SimpleNamespace(id=uuid4()),
    )
    return ExecutionService._strict_spec(None, leg, Mock(), operation, test_attribution())


@pytest.mark.parametrize("scope", ["pool", "operation"])
def test_allocation_rate_bucket_scope(scope: str) -> None:
    allocation = _allocation(2)
    vault_pool = uuid4()
    allocation_scope = _AllocationScope(vault_pool, scope)
    search = _spec(allocation, allocation_scope, UsageOperation.SEARCH)
    fetch = _spec(allocation, allocation_scope, UsageOperation.FETCH)
    assert search is not None and fetch is not None
    search_bucket = search.windows[0].bucket_id
    fetch_bucket = fetch.windows[0].bucket_id
    assert str(vault_pool) in search_bucket
    assert (search_bucket == fetch_bucket) is (scope == "pool")
    other = _spec(allocation, _AllocationScope(uuid4(), scope), UsageOperation.SEARCH)
    assert other is not None and other.windows[0].bucket_id != search_bucket


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["pool", "operation"])
async def test_search_debit_blocks_fetch_only_in_shared_scope(
    scope: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    allocation = _allocation(1)
    allocation_scope = _AllocationScope(uuid4(), scope)
    search = _spec(allocation, allocation_scope, UsageOperation.SEARCH)
    fetch = _spec(allocation, allocation_scope, UsageOperation.FETCH)
    assert search is not None and fetch is not None
    used = {search.windows[0].bucket_id: Decimal(1)}

    async def rate_used(_session, bucket_id, **_kwargs):
        return used.get(bucket_id, Decimal(0))

    monkeypatch.setattr("polyweb.persistence.limit_repository._rate_used_in_window", rate_used)
    monkeypatch.setattr(
        "polyweb.persistence.limit_repository._window_retry_after_seconds",
        AsyncMock(return_value=1),
    )
    args = {
        "operation": LimitOperation.FETCH,
        "created": datetime.now(UTC),
        "check_concurrency": False,
    }
    if scope == "pool":
        with pytest.raises(LimitDeniedError):
            await _strict_capacity_check(Mock(), fetch, **args)
    else:
        await _strict_capacity_check(Mock(), fetch, **args)


@pytest.mark.parametrize("base_rate", [None, 0])
def test_null_rate_is_unlimited_but_zero_is_a_strict_limit(base_rate: int | None) -> None:
    spec = _spec(_allocation(base_rate), _AllocationScope(uuid4(), "pool"), UsageOperation.SEARCH)
    assert spec is not None
    if base_rate is None:
        assert not spec.windows
    else:
        assert len(spec.windows) == 1 and spec.windows[0].limit_units == 0


def test_allocation_scope_reads_materialized_identity() -> None:
    key_pool_id = uuid4()
    allocation = replace(_allocation(3), key_pool_id=key_pool_id, limit_scope="pool")
    assert _allocation_scope(allocation) == _AllocationScope(key_pool_id, "pool")


@pytest.mark.parametrize("scope", ["pool", "invalid"])
def test_allocation_scope_rejects_invalid_scope(scope: str) -> None:
    with pytest.raises(ExecutionBindingMissing):
        _allocation_scope(replace(_allocation(3), limit_scope=scope))


def test_allocation_scope_revalidation_rejects_changed_scope() -> None:
    key_pool_id = uuid4()
    with pytest.raises(ExecutionBindingMissing):
        _check_allocation_scope(
            replace(_allocation(3), key_pool_id=key_pool_id), _AllocationScope(key_pool_id, "pool")
        )


class _FakeReservation:
    def __init__(self, project_id: UUID) -> None:
        self.key = ("admission", project_id, uuid4())
        self.released = 0

    def release(self) -> None:
        self.released += 1


class _FakeAuthority:
    def __init__(self, *, now_value: float = 100.0, max_wait: float = 5.0) -> None:
        self._now = now_value
        self.default_max_wait_seconds = max_wait
        self.reservations: list[tuple[UUID, int, _FakeReservation]] = []

    def now(self) -> float:
        return self._now

    def reserve_admission(self, *, project_id: UUID, payload_bytes: int) -> _FakeReservation:
        reservation = _FakeReservation(project_id)
        self.reservations.append((project_id, payload_bytes, reservation))
        return reservation


def _service(*, authority: _FakeAuthority | None = None) -> ExecutionService:
    return ExecutionService(
        repository=cast(SQLiteRepository, Mock()),
        secret_store=cast(EncryptedDbSecretStore, Mock()),
        authority=cast(ExecutionAuthority, authority) if authority is not None else None,
        host_authority=authority is not None,
    )


@pytest.mark.asyncio
async def test_admitted_without_authority_sets_and_resets_gate() -> None:
    service = _service()
    project_id = uuid4()
    seen_gate = None

    async def op() -> str:
        nonlocal seen_gate
        seen_gate = _ADMISSION_GATE.get()
        assert seen_gate is not None
        assert seen_gate.admission_key is None
        return "ok"

    result = await service._admitted(
        project_id,
        op,
        deadline=time.monotonic() + 5.0,
        payload_bytes=64,
    )

    assert result == "ok"
    assert seen_gate is not None and seen_gate.released is True
    assert _ADMISSION_GATE.get() is None
    assert not service._admission_locks[project_id].locked()


@pytest.mark.asyncio
async def test_admitted_contended_waiter_reserves_authority_and_releases_on_exit() -> None:
    authority = _FakeAuthority(now_value=200.0, max_wait=5.0)
    service = _service(authority=authority)
    project_id = uuid4()
    entered_first = asyncio.Event()
    release_first = asyncio.Event()
    observed_keys: list[object] = []

    async def first_op() -> str:
        entered_first.set()
        await release_first.wait()
        return "first"

    async def second_op() -> str:
        gate = _ADMISSION_GATE.get()
        assert gate is not None
        observed_keys.append(gate.admission_key)
        return "second"

    first_task = asyncio.create_task(
        service._admitted(project_id, first_op, deadline=210.0, payload_bytes=32)
    )
    await entered_first.wait()
    second_task = asyncio.create_task(
        service._admitted(project_id, second_op, deadline=210.0, payload_bytes=128)
    )
    await asyncio.sleep(0)
    assert len(authority.reservations) == 1
    reserved_project, reserved_bytes, reservation = authority.reservations[0]
    assert reserved_project == project_id
    assert reserved_bytes == 128

    release_first.set()
    assert await first_task == "first"
    assert await second_task == "second"
    assert observed_keys == [reservation.key]
    assert reservation.released >= 1
    assert not service._admission_locks[project_id].locked()


@pytest.mark.asyncio
async def test_admitted_timeout_releases_reservation_and_raises_queue_expired() -> None:
    authority = _FakeAuthority(now_value=300.0, max_wait=5.0)
    service = _service(authority=authority)
    project_id = uuid4()
    held = asyncio.Event()
    release_holder = asyncio.Event()

    async def holder() -> None:
        held.set()
        await release_holder.wait()

    holder_task = asyncio.create_task(
        service._admitted(project_id, holder, deadline=310.0, payload_bytes=16)
    )
    await held.wait()
    try:
        with pytest.raises(ExecutionQueueExpired):
            await service._admitted(
                project_id,
                AsyncMock(return_value="never"),
                deadline=300.01,
                payload_bytes=96,
            )
    finally:
        release_holder.set()
        await holder_task

    assert len(authority.reservations) == 1
    assert authority.reservations[0][2].released == 1


@pytest.mark.asyncio
async def test_admitted_cancellation_and_operation_error_always_cleanup() -> None:
    authority = _FakeAuthority(now_value=400.0, max_wait=5.0)
    service = _service(authority=authority)
    project_id = uuid4()
    held = asyncio.Event()
    release_holder = asyncio.Event()

    async def holder() -> None:
        held.set()
        await release_holder.wait()

    holder_task = asyncio.create_task(
        service._admitted(project_id, holder, deadline=410.0, payload_bytes=16)
    )
    await held.wait()
    cancelled_task = asyncio.create_task(
        service._admitted(
            project_id,
            AsyncMock(return_value="never"),
            deadline=410.0,
            payload_bytes=48,
        )
    )
    await asyncio.sleep(0)
    cancelled_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled_task
    assert len(authority.reservations) == 1
    assert authority.reservations[0][2].released == 1

    release_holder.set()
    await holder_task

    async def failing_op() -> str:
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        await service._admitted(project_id, failing_op, deadline=410.0, payload_bytes=16)
    assert _ADMISSION_GATE.get() is None
    assert not service._admission_locks[project_id].locked()
