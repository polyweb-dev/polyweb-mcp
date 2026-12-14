"""Strict pool/project capacity behavior over the real SQLite store.

The acceptance example is project A ``4/s``, project B ``6/s`` under one shared
pool of ``10/s``: A must stop at four attempts while B is idle, and concurrent
child processes must never over-admit. These tests use short windows only where
the check is synchronous; the cross-process case uses one-hour windows so
process startup time cannot make the result flaky.
"""

from __future__ import annotations

import asyncio
import json
import multiprocessing
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, cast
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from polyweb.models.credentials import CredentialOperation
from polyweb.models.observability import ActorType, ExecutionAttribution
from polyweb.models.projects import (
    DEFAULT_INSTALLATION_ACCOUNT_ID,
    CredentialOwnerScope,
)
from polyweb.models.provider_limits import (
    AuthMode,
    LimitAdmission,
    LimitDeniedError,
    LimitOperation,
    LimitStoreUnavailable,
    RateReservation,
    RateWindowName,
)
from polyweb.models.schema_enums import UpstreamScope
from polyweb.persistence.bindings import ProjectBindingRepository
from polyweb.persistence.credentials import CredentialRepository
from polyweb.persistence.limit_repository import (
    LimitRepository,
    StrictAttemptSpec,
    StrictWindowSpec,
)
from polyweb.persistence.limit_rows import LimitAdmissionRow, RateAttemptRow
from polyweb.persistence.limit_strict import StrictReservation
from polyweb.persistence.pools import (
    PoolAllocationRepository,
    UpstreamPoolRepository,
)
from polyweb.persistence.storage import SQLiteRepository
from tests.fixtures.execution import FIXTURE_ACTOR, seed_execution_project
from tests.integration.persistence import _strict_capacity_worker as worker_module

_SEARCH = CredentialOperation.SEARCH
_KEYED = AuthMode.KEYED
_POOL_LIMIT = 10
_A_LIMIT = 4
_B_LIMIT = 6
_LONG_WINDOW = 3600


@dataclass(frozen=True)
class CapacityWorld:
    repo: SQLiteRepository
    a: ExecutionAttribution
    b: ExecutionAttribution
    credentials: dict[str, UUID]
    bindings: dict[str, UUID]
    pool_id: UUID
    project_a_bucket: str
    project_b_bucket: str
    pool_bucket: str

    def spec(
        self, key: str, *, windows: tuple[StrictWindowSpec, ...] | None = None
    ) -> StrictAttemptSpec:
        project = self.a if key.startswith("a") else self.b
        if windows is None:
            project_limit = _A_LIMIT if key.startswith("a") else _B_LIMIT
            project_bucket = self.project_a_bucket if key.startswith("a") else self.project_b_bucket
            windows = (
                StrictWindowSpec(project_bucket, _LONG_WINDOW, project_limit),
                StrictWindowSpec(self.pool_bucket, _LONG_WINDOW, _POOL_LIMIT),
            )
        return StrictAttemptSpec(
            project_id=project.project_id,
            credential_id=self.credentials[key],
            binding_id=self.bindings[key],
            pool_id=self.pool_id,
            windows=windows,
            actor_type=ActorType.HUMAN,
            actor_id=project.actor_id,
        )


async def seed_capacity_world(repo: SQLiteRepository) -> CapacityWorld:
    """Seed project A, project B, three credentials, one pool, two allocations."""

    a = await seed_execution_project(repo, name="A")
    b = await seed_execution_project(repo, user_id=a.actor_id, name="B")
    credentials: dict[str, UUID] = {}
    bindings: dict[str, UUID] = {}
    async with repo.session() as session:
        credentials_repo = CredentialRepository(session)
        bindings_repo = ProjectBindingRepository(session)
        for key, project, label in (
            ("a1", a, "fake-a1"),
            ("a2", a, "fake-a2"),
            ("b1", b, "fake-b1"),
        ):
            credential = await credentials_repo.insert_credential(
                account_id=DEFAULT_INSTALLATION_ACCOUNT_ID,
                provider_type="exa",
                owner_scope=CredentialOwnerScope.PROJECT,
                owner_project_id=project.project_id,
                label=label,
                auth_mode="api_key",
                created_by=project.actor_id,
            )
            binding = await bindings_repo.create(
                project_id=project.project_id,
                credential_id=credential.id,
                credential_scope=CredentialOwnerScope.PROJECT,
                route_label=label,
                created_by=project.actor_id,
            )
            enabled = await bindings_repo.set_enabled_operations(
                project_id=project.project_id,
                binding_id=binding.id,
                operations=frozenset({_SEARCH}),
                expected_version=binding.version,
            )
            assert enabled is not None
            credentials[key] = credential.id
            bindings[key] = binding.id

        pool = await UpstreamPoolRepository(session).create_pool(
            account_id=DEFAULT_INSTALLATION_ACCOUNT_ID,
            provider_type="exa",
            upstream_scope=UpstreamScope.ACCOUNT,
            pool_key=f"capacity-{uuid4().hex[:10]}",
            label="capacity pool",
            constraints=[
                {
                    "kind": "rate",
                    "algorithm": "trailing_window",
                    "window": _LONG_WINDOW,
                    "limit": _POOL_LIMIT,
                }
            ],
        )
        pools = UpstreamPoolRepository(session)
        for credential_id in credentials.values():
            await pools.link_credential(
                credential_id=credential_id,
                operation=_SEARCH,
                pool_id=pool.id,
                provider_type="exa",
            )
        allocations = PoolAllocationRepository(session)
        await allocations.create(
            project_id=a.project_id,
            pool_id=pool.id,
            operation=_SEARCH,
            base_rate=_A_LIMIT,
            rate_window_seconds=_LONG_WINDOW,
            granted_by=a.actor_id,
        )
        await allocations.create(
            project_id=b.project_id,
            pool_id=pool.id,
            operation=_SEARCH,
            base_rate=_B_LIMIT,
            rate_window_seconds=_LONG_WINDOW,
            granted_by=b.actor_id,
        )
        await session.commit()

    return CapacityWorld(
        repo=repo,
        a=a,
        b=b,
        credentials=credentials,
        bindings=bindings,
        pool_id=pool.id,
        project_a_bucket=f"project:{a.project_id}:{pool.id}:search",
        project_b_bucket=f"project:{b.project_id}:{pool.id}:search",
        pool_bucket=f"pool:{pool.id}:search:{_LONG_WINDOW}",
    )


@pytest_asyncio.fixture
async def world(tmp_path: Path) -> AsyncIterator[CapacityWorld]:
    repo = await SQLiteRepository.open(tmp_path / "capacity.db")
    try:
        yield await seed_capacity_world(repo)
    finally:
        await repo.close()


async def _reserve(
    repo: SQLiteRepository,
    *,
    attempt_id: str,
    spec: StrictAttemptSpec,
    created_at: datetime | None = None,
) -> object:
    return await repo.limits.reserve_strict(
        attempt_id=attempt_id,
        provider="exa",
        operation=LimitOperation.SEARCH,
        auth_mode=_KEYED,
        spec=spec,
        created_at=created_at,
    )


async def _attempt_units(repo: SQLiteRepository, bucket: str) -> Decimal:
    rows = await _attempt_rows(repo, bucket)
    return sum((Decimal(row.units_text) for row in rows), Decimal("0"))


async def _attempt_rows(repo: SQLiteRepository, bucket: str) -> list[RateAttemptRow]:
    async with repo.session() as session:
        return list(
            (
                await session.execute(
                    select(RateAttemptRow).where(RateAttemptRow.bucket_id == bucket)
                )
            )
            .scalars()
            .all()
        )


async def test_limit_one_per_second_denies_the_second_attempt(world: CapacityWorld) -> None:
    bucket = "a2:limit-one"
    spec = world.spec("a1", windows=(StrictWindowSpec(bucket, 1, 1),))
    await _reserve(world.repo, attempt_id="one-first", spec=spec)

    with pytest.raises(LimitDeniedError) as denial:
        await _reserve(world.repo, attempt_id="one-second", spec=spec)

    assert bucket in denial.value.reasons
    assert len(await _attempt_rows(world.repo, bucket)) == 1


async def test_reverse_timestamp_order_never_admits_both(world: CapacityWorld) -> None:
    bucket = "a2:reverse-clock"
    spec = world.spec("a1", windows=(StrictWindowSpec(bucket, 1, 1),))
    later = datetime.now(UTC) + timedelta(milliseconds=250)

    await _reserve(world.repo, attempt_id="reverse-late", spec=spec, created_at=later)
    with pytest.raises(LimitDeniedError) as denial:
        await _reserve(world.repo, attempt_id="reverse-early", spec=spec)

    assert bucket in denial.value.reasons
    assert len(await _attempt_rows(world.repo, bucket)) == 1


async def test_same_attempt_id_debits_once_and_changed_spec_is_refused(
    world: CapacityWorld,
) -> None:
    bucket = "a2:idempotent"
    spec = world.spec("a1", windows=(StrictWindowSpec(bucket, 10, 10),))
    first = await _reserve(world.repo, attempt_id="same-id", spec=spec)
    replay = await _reserve(world.repo, attempt_id="same-id", spec=spec)

    assert replay.idempotent is True
    assert len(await _attempt_rows(world.repo, bucket)) == 1
    assert await _attempt_units(world.repo, bucket) == Decimal("1")
    assert first.state == "reserved"

    changed = replace(spec, windows=(StrictWindowSpec("a2:idempotent-other", 10, 10),))
    with pytest.raises(LimitDeniedError) as denial:
        await _reserve(world.repo, attempt_id="same-id", spec=changed)
    assert "attempt_spec_conflict" in denial.value.reasons
    assert len(await _attempt_rows(world.repo, bucket)) == 1


async def test_settle_then_release_keeps_the_debit(world: CapacityWorld) -> None:
    bucket = "a2:settled-release"
    spec = world.spec("a1", windows=(StrictWindowSpec(bucket, 10, 10),))
    await _reserve(world.repo, attempt_id="settled", spec=spec)

    assert await world.repo.limits.settle_strict(attempt_id="settled", outcome="completed") is True
    assert (
        await world.repo.limits.release_strict(attempt_id="settled", bucket_ids=[bucket]) is False
    )

    admission = await world.repo.limits.get_admission("settled")
    assert admission is not None
    assert admission.state != "released"
    assert len(await _attempt_rows(world.repo, bucket)) == 1
    assert await _attempt_units(world.repo, bucket) == Decimal("1")

    limited = world.spec("a1", windows=(StrictWindowSpec(bucket, 10, 1),))
    with pytest.raises(LimitDeniedError) as denial:
        await _reserve(world.repo, attempt_id="after-settle", spec=limited)
    assert bucket in denial.value.reasons


async def test_released_attempt_replay_is_refused(world: CapacityWorld) -> None:
    bucket = "a2:released-replay"
    spec = world.spec("a1", windows=(StrictWindowSpec(bucket, 10, 10),))
    await _reserve(world.repo, attempt_id="released", spec=spec)
    assert (
        await world.repo.limits.release_strict(attempt_id="released", bucket_ids=[bucket]) is True
    )

    with pytest.raises(LimitDeniedError) as denial:
        await _reserve(world.repo, attempt_id="released", spec=spec)
    assert "attempt_already_settled" in denial.value.reasons
    assert await _attempt_rows(world.repo, bucket) == []


def _native_admission(attempt_id: str) -> LimitAdmission:
    created = datetime.now(UTC)
    return LimitAdmission(
        **FIXTURE_ACTOR,
        attempt_id=attempt_id,
        provider="exa",
        operation=LimitOperation.SEARCH,
        auth_mode=_KEYED,
        pool_id=None,
        reserved_crd=Decimal("0"),
        reserved_native=None,
        state="reserved",
        created_at=created,
        expires_at=created + timedelta(seconds=60),
        rate_reservations=[
            RateReservation(
                bucket_id="exa:keyed:1m",
                window=RateWindowName.MINUTE,
                units=Decimal("1"),
            )
        ],
    )


async def test_strict_and_native_reservations_share_one_attempt_namespace(
    world: CapacityWorld,
) -> None:
    spec = world.spec("a1", windows=(StrictWindowSpec("a2:collision", 10, 10),))
    await _reserve(world.repo, attempt_id="strict-first", spec=spec)
    with pytest.raises(LimitDeniedError) as strict_denial:
        await world.repo.limits.reserve(_native_admission("strict-first"))
    assert "attempt_identity_conflict" in strict_denial.value.reasons

    await world.repo.limits.reserve(_native_admission("native-first"))
    with pytest.raises(LimitDeniedError) as native_denial:
        await _reserve(world.repo, attempt_id="native-first", spec=spec)
    assert "attempt_identity_conflict" in native_denial.value.reasons


async def test_two_credentials_of_one_project_share_one_allowance(
    world: CapacityWorld,
) -> None:
    spec_a1 = world.spec("a1")
    spec_a2 = world.spec("a2")

    admitted = 0
    for index in range(2):
        await _reserve(world.repo, attempt_id=f"share-a1-{index}", spec=spec_a1)
        admitted += 1
        await _reserve(world.repo, attempt_id=f"share-a2-{index}", spec=spec_a2)
        admitted += 1

    with pytest.raises(LimitDeniedError) as denial:
        await _reserve(world.repo, attempt_id="share-a2-over", spec=spec_a2)

    assert admitted == _A_LIMIT
    assert world.project_a_bucket in denial.value.reasons
    assert await _attempt_units(world.repo, world.project_a_bucket) == Decimal(str(_A_LIMIT))


async def test_durable_capacity_rows_carry_the_verified_actor(world: CapacityWorld) -> None:
    spec = world.spec("a1", windows=(StrictWindowSpec("a2:actor", 10, 10),))
    await _reserve(world.repo, attempt_id="actor-attempt", spec=spec)

    async with world.repo.session() as session:
        admission = await session.get(LimitAdmissionRow, "actor-attempt")
        attempts = list(
            (
                await session.execute(
                    select(RateAttemptRow).where(RateAttemptRow.attempt_id == "actor-attempt")
                )
            )
            .scalars()
            .all()
        )
    assert admission is not None
    assert attempts

    admission_columns = set(LimitAdmissionRow.__table__.columns.keys())
    attempt_columns = set(RateAttemptRow.__table__.columns.keys())
    missing_admission = {"actor_type", "actor_id"} - admission_columns
    missing_attempts = {"actor_type", "actor_id"} - attempt_columns
    assert not missing_admission, (
        "strict admission rows do not persist the verified actor; "
        f"columns are {sorted(admission_columns)}"
    )
    assert not missing_attempts, (
        "strict rate-attempt rows do not persist the verified actor; "
        f"columns are {sorted(attempt_columns)}"
    )
    assert admission.actor_type == ActorType.HUMAN.value
    assert admission.actor_id == str(world.a.actor_id)
    assert attempts[0].actor_type == ActorType.HUMAN.value
    assert attempts[0].actor_id == str(world.a.actor_id)


def _flaky_factory(real_factory: Any, seam: str) -> Any:
    class FlakySession:
        def __init__(self, session: Any) -> None:
            self._session = session

        async def __aenter__(self) -> FlakySession:
            await self._session.__aenter__()
            return self

        async def __aexit__(self, *exc: object) -> object:
            return await self._session.__aexit__(*exc)

        async def execute(self, statement: object, *args: object, **kwargs: object) -> object:
            if seam == "begin" and str(statement) == "BEGIN IMMEDIATE":
                raise OperationalError("BEGIN IMMEDIATE", {}, Exception("store unavailable"))
            return await self._session.execute(statement, *args, **kwargs)

        async def commit(self) -> None:
            if seam == "commit":
                raise OperationalError("COMMIT", {}, Exception("store unavailable"))
            await self._session.commit()

        def __getattr__(self, name: str) -> object:
            return getattr(self._session, name)

    def factory(*args: object, **kwargs: object) -> FlakySession:
        return FlakySession(real_factory(*args, **kwargs))

    return factory


@pytest.mark.parametrize("seam", ["begin", "commit"])
async def test_store_failure_fails_closed_without_partial_rows(
    world: CapacityWorld, seam: str
) -> None:
    failing = LimitRepository(_flaky_factory(world.repo._session_factory, seam))
    spec = world.spec("a1", windows=(StrictWindowSpec("a2:store-failure", 10, 10),))
    attempt_id = f"store-failure-{seam}"

    with pytest.raises(LimitStoreUnavailable):
        await failing.reserve_strict(
            attempt_id=attempt_id,
            provider="exa",
            operation=LimitOperation.SEARCH,
            auth_mode=_KEYED,
            spec=spec,
        )

    assert await world.repo.limits.get_admission(attempt_id) is None
    assert await _attempt_rows(world.repo, "a2:store-failure") == []


def test_a4_b6_pool10_child_processes_never_over_admit(tmp_path: Path) -> None:
    db_path = tmp_path / "capacity-process.db"
    identity: dict[str, str] = {}

    async def seed() -> None:
        repo = await SQLiteRepository.open(db_path)
        try:
            world = await seed_capacity_world(repo)
            identity.update(
                {
                    "project_a": str(world.a.project_id),
                    "project_b": str(world.b.project_id),
                    "credential_a": str(world.credentials["a1"]),
                    "binding_a": str(world.bindings["a1"]),
                    "credential_b": str(world.credentials["b1"]),
                    "binding_b": str(world.bindings["b1"]),
                    "project_a_bucket": world.project_a_bucket,
                    "project_b_bucket": world.project_b_bucket,
                    "pool_bucket": world.pool_bucket,
                }
            )
        finally:
            await repo.close()

    asyncio.run(seed())

    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(4)
    results_queue = context.Queue()
    tasks = [
        (
            str(db_path),
            identity["project_a"],
            identity["credential_a"],
            identity["binding_a"],
            identity["project_a_bucket"],
            identity["pool_bucket"],
            _A_LIMIT,
            "A",
            barrier,
        ),
        (
            str(db_path),
            identity["project_a"],
            identity["credential_a"],
            identity["binding_a"],
            identity["project_a_bucket"],
            identity["pool_bucket"],
            _A_LIMIT,
            "A",
            barrier,
        ),
        (
            str(db_path),
            identity["project_b"],
            identity["credential_b"],
            identity["binding_b"],
            identity["project_b_bucket"],
            identity["pool_bucket"],
            _B_LIMIT,
            "B",
            barrier,
        ),
        (
            str(db_path),
            identity["project_b"],
            identity["credential_b"],
            identity["binding_b"],
            identity["project_b_bucket"],
            identity["pool_bucket"],
            _B_LIMIT,
            "B",
            barrier,
        ),
    ]
    processes = [
        context.Process(target=worker_module.run_worker, args=(*task, results_queue))
        for task in tasks
    ]
    for process in processes:
        process.start()
    for process in processes:
        process.join(timeout=120)
    assert all(not process.is_alive() for process in processes), (
        "a spawned capacity worker did not exit within 120 seconds"
    )
    assert all(process.exitcode == 0 for process in processes), (
        f"a spawned capacity worker crashed: {[process.exitcode for process in processes]}"
    )
    results = [results_queue.get(timeout=30) for _ in processes]
    results_queue.close()

    admitted_a = sum(result["admitted"] for result in results if result["project"] == "A")
    admitted_b = sum(result["admitted"] for result in results if result["project"] == "B")
    denied = sum(result["denied"] for result in results)
    errors = [error for result in results for error in result["errors"]]

    assert errors == []
    assert admitted_a == _A_LIMIT
    assert admitted_b == _B_LIMIT
    assert admitted_a + admitted_b == _POOL_LIMIT
    assert denied == 6

    async def counts() -> tuple[Decimal, Decimal, Decimal]:
        repo = await SQLiteRepository.open(db_path)
        try:
            return (
                await _attempt_units(repo, identity["pool_bucket"]),
                await _attempt_units(repo, identity["project_a_bucket"]),
                await _attempt_units(repo, identity["project_b_bucket"]),
            )
        finally:
            await repo.close()

    pool_units, a_units, b_units = asyncio.run(counts())
    assert pool_units == Decimal(str(_POOL_LIMIT))
    assert a_units == Decimal(str(_A_LIMIT))
    assert b_units == Decimal(str(_B_LIMIT))


# ------------------------------------------------- per-dispatch retry charging


async def _strict(
    repo: SQLiteRepository, *, attempt_id: str, spec: StrictAttemptSpec
) -> StrictReservation:
    return await repo.limits.reserve_strict(
        attempt_id=attempt_id,
        provider="exa",
        operation=LimitOperation.SEARCH,
        auth_mode=_KEYED,
        spec=spec,
    )


async def _admission_payload(repo: SQLiteRepository, attempt_id: str) -> dict[str, Any]:
    async with repo.session() as session:
        row = await session.get(LimitAdmissionRow, attempt_id)
    assert row is not None and row.rate_reservations_json is not None
    return json.loads(row.rate_reservations_json)


async def _rows_of(repo: SQLiteRepository, attempt_id: str) -> list[RateAttemptRow]:
    async with repo.session() as session:
        rows = await session.scalars(
            select(RateAttemptRow)
            .where(RateAttemptRow.attempt_id == attempt_id)
            .order_by(RateAttemptRow.bucket_id)
        )
        return list(rows.all())


def _charger(reservation: StrictReservation) -> Callable[[], Awaitable[StrictReservation]]:
    assert reservation.charge_next_dispatch is not None
    return reservation.charge_next_dispatch


def _completer(reservation: StrictReservation) -> Callable[[], Awaitable[None]]:
    assert reservation.complete_dispatch is not None
    return reservation.complete_dispatch


_ATTRIBUTION = (
    "provider",
    "auth_mode",
    "operation",
    "unit",
    "units_text",
    "window",
    "project_id",
    "credential_id",
    "binding_id",
    "upstream_pool_id",
    "request_id",
    "actor_type",
    "actor_id",
)


async def test_replayed_retry_debits_one_child_row_per_window(world: CapacityWorld) -> None:
    """The runner's retry replays the attempt and charges ``#d<n>`` children."""

    spec = replace(
        world.spec(
            "a1",
            windows=(
                StrictWindowSpec("a2:retry-hour", 3600, 10),
                StrictWindowSpec("a2:retry", 60, 10),
            ),
        ),
        request_id="req-retry",
    )
    first = await _strict(world.repo, attempt_id="retry", spec=spec)
    await _completer(first)()
    assert (await _admission_payload(world.repo, "retry"))["dispatch_completed"] is True

    replay = await _strict(world.repo, attempt_id="retry", spec=spec)
    assert replay.idempotent is True
    charged = await _charger(replay)()

    assert (charged.attempt_id, charged.bucket_ids, charged.pool_id, charged.state) == (
        "retry",
        ("a2:retry-hour", "a2:retry"),
        world.pool_id,
        "reserved",
    )
    assert charged.idempotent is False
    assert (await _admission_payload(world.repo, "retry"))["dispatch_completed"] is False
    originals = await _rows_of(world.repo, "retry")
    children = await _rows_of(world.repo, "retry#d1")
    assert [row.bucket_id for row in children] == ["a2:retry", "a2:retry-hour"]
    for original, child in zip(originals, children, strict=True):
        assert child.bucket_id == original.bucket_id
        assert [getattr(child, name) for name in _ATTRIBUTION] == [
            getattr(original, name) for name in _ATTRIBUTION
        ]
        started = datetime.fromisoformat(child.attempted_at)
        assert started == charged.created_at
        assert datetime.fromisoformat(child.expires_at) - started == timedelta(
            seconds=int(original.window)
        )
    assert children[0].request_id == "req-retry"

    await _completer(charged)()
    await _charger(charged)()
    assert [row.bucket_id for row in await _rows_of(world.repo, "retry#d2")] == [
        "a2:retry",
        "a2:retry-hour",
    ]
    assert await _attempt_units(world.repo, "a2:retry") == Decimal("3")


async def test_retry_at_a_one_unit_ceiling_is_denied_before_the_send(
    world: CapacityWorld,
) -> None:
    spec = world.spec("a1", windows=(StrictWindowSpec("a2:retry-ceiling", 3600, 1),))
    reservation = await _strict(world.repo, attempt_id="ceiling", spec=spec)
    await _completer(reservation)()

    with pytest.raises(LimitDeniedError) as denial:
        await _charger(reservation)()

    assert denial.value.reasons == ["a2:retry-ceiling"]
    assert await _rows_of(world.repo, "ceiling#d1") == []
    assert (await _admission_payload(world.repo, "ceiling"))["dispatch_completed"] is True


@pytest.mark.parametrize(
    ("cap", "reason"),
    [
        ({"pool_max_concurrency": 1}, "pool_concurrent_cap"),
        ({"project_max_concurrency": 1}, "project_concurrent_cap"),
    ],
)
async def test_retry_waits_for_its_own_uncertain_send_and_for_other_holders(
    world: CapacityWorld, cap: dict[str, int], reason: str
) -> None:
    windows = (StrictWindowSpec(f"a2:retry-{reason}", 3600, 10),)
    spec = replace(world.spec("a1", windows=windows), **cap)
    first = await _strict(world.repo, attempt_id=f"held-{reason}", spec=spec)

    with pytest.raises(LimitDeniedError) as own:
        await _charger(first)()
    assert own.value.reasons == [reason]

    await _completer(first)()
    other = await _strict(world.repo, attempt_id=f"other-{reason}", spec=spec)
    with pytest.raises(LimitDeniedError) as busy:
        await _charger(first)()
    assert busy.value.reasons == [reason]

    await _completer(other)()
    await _charger(first)()
    assert len(await _rows_of(world.repo, f"held-{reason}#d1")) == 1


async def test_retry_of_a_settled_or_unknown_attempt_is_refused(world: CapacityWorld) -> None:
    spec = world.spec("a1", windows=(StrictWindowSpec("a2:retry-settled", 3600, 10),))
    await _strict(world.repo, attempt_id="settled-retry", spec=spec)
    assert await world.repo.limits.settle_strict(attempt_id="settled-retry", outcome="failed")

    with pytest.raises(LimitDeniedError) as settled:
        await world.repo.limits.charge_strict_dispatch(attempt_id="settled-retry", spec=spec)
    with pytest.raises(LimitDeniedError) as unknown:
        await world.repo.limits.charge_strict_dispatch(attempt_id="never-reserved", spec=spec)

    assert settled.value.reasons == ["attempt_already_settled"]
    assert settled.value.error.provider == f"pool:{world.pool_id}"
    assert unknown.value.reasons == ["attempt_already_settled"]
    assert unknown.value.error.provider == "attempt"
    assert await _rows_of(world.repo, "settled-retry#d1") == []


@pytest.mark.parametrize("seam", ["begin", "commit"])
async def test_retry_charge_store_failure_fails_closed(world: CapacityWorld, seam: str) -> None:
    spec = world.spec("a1", windows=(StrictWindowSpec(f"a2:retry-store-{seam}", 3600, 10),))
    reservation = await _strict(world.repo, attempt_id=f"retry-store-{seam}", spec=spec)
    await _completer(reservation)()
    failing = LimitRepository(_flaky_factory(world.repo._session_factory, seam))

    with pytest.raises(LimitStoreUnavailable):
        await failing.charge_strict_dispatch(attempt_id=f"retry-store-{seam}", spec=spec)

    assert await _rows_of(world.repo, f"retry-store-{seam}#d1") == []
    payload = await _admission_payload(world.repo, f"retry-store-{seam}")
    assert payload["dispatch_completed"] is True


async def test_complete_dispatch_only_marks_a_reserved_strict_attempt(
    world: CapacityWorld,
) -> None:
    spec = world.spec("a1", windows=(StrictWindowSpec("a2:complete", 3600, 10),))
    await _strict(world.repo, attempt_id="complete-settled", spec=spec)
    await world.repo.limits.settle_strict(attempt_id="complete-settled", outcome="completed")

    await world.repo.limits.complete_dispatch("complete-settled")
    await world.repo.limits.complete_dispatch("complete-unknown")

    assert "dispatch_completed" not in await _admission_payload(world.repo, "complete-settled")
    assert await world.repo.limits.get_admission("complete-unknown") is None


@pytest.mark.parametrize("seam", ["begin", "commit"])
async def test_complete_dispatch_store_failure_keeps_the_slot(
    world: CapacityWorld, seam: str
) -> None:
    spec = world.spec("a1", windows=(StrictWindowSpec(f"a2:complete-{seam}", 3600, 10),))
    await _strict(world.repo, attempt_id=f"complete-{seam}", spec=spec)
    failing = LimitRepository(_flaky_factory(world.repo._session_factory, seam))

    with pytest.raises(LimitStoreUnavailable):
        await failing.complete_dispatch(f"complete-{seam}")

    assert "dispatch_completed" not in await _admission_payload(world.repo, f"complete-{seam}")


class _FrozenClock:
    """Controllable UTC datetime replacement for deterministic sliding-window tests."""

    def __init__(self, current: datetime) -> None:
        self.current = current

    def now(self, tz: Any = None) -> datetime:
        return self.current if tz is not None else self.current.replace(tzinfo=None)

    def advance(self, seconds: int) -> datetime:
        self.current += timedelta(seconds=seconds)
        return self.current


async def test_unsent_retry_release_refunds_only_child_and_expires_at_original_window(
    world: CapacityWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """POLYWEBMCP-101: abandoning a charged #d1 retry at t=30s refunds #d1, not t=0 parent."""
    from polyweb.services.monitoring import _CapacityCharger

    clock = _FrozenClock(datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC))
    monkeypatch.setattr("polyweb.persistence.limit_repository.datetime", clock)

    bucket = "a2:unsent-retry-60s"
    spec = world.spec("a1", windows=(StrictWindowSpec(bucket, 60, 2),))
    attempt_id = "retry-unsent-60s"

    async def reserve() -> StrictReservation:
        return await world.repo.limits.reserve_strict(
            attempt_id=attempt_id,
            provider="exa",
            operation=LimitOperation.SEARCH,
            auth_mode=_KEYED,
            spec=spec,
        )

    async def settle(outcome: str) -> None:
        await world.repo.limits.settle_strict(
            attempt_id=attempt_id,
            outcome=cast(Literal["completed", "failed", "uncertain"], outcome),
        )

    async def release(reservation: Any) -> None:
        await world.repo.limits.release_strict(
            attempt_id=attempt_id,
            bucket_ids=tuple(reservation.bucket_ids),
        )

    charger = _CapacityCharger(
        reserve=reserve,
        settle=settle,
        release=release,
        limits=None,
        request=None,
    )

    # t=0: initial send reaches upstream and gets a retryable 500 response.
    send1 = await charger.begin(mark_started=True)
    await charger.end(send1, result=type("_Resp", (), {"status_code": 500})(), retryable=True)
    assert len(await _rows_of(world.repo, attempt_id)) == 1

    # t=30s: retry charges #d1, then is abandoned before sending.
    clock.advance(30)
    send2 = await charger.begin(mark_started=False)
    assert len(await _rows_of(world.repo, f"{attempt_id}#d1")) == 1

    await charger.end(send2, error=RuntimeError("deadline expired before send"), retryable=False)
    await charger.finalize(error=RuntimeError("deadline expired before send"))

    # Parent t=0 debit must survive; unsent #d1 debit at t=30s must vanish.
    parent_rows = await _rows_of(world.repo, attempt_id)
    child_rows = await _rows_of(world.repo, f"{attempt_id}#d1")
    assert len(parent_rows) == 1
    assert datetime.fromisoformat(parent_rows[0].attempted_at) == datetime(
        2026, 6, 1, 12, 0, 0, tzinfo=UTC
    )
    assert child_rows == []
    assert await _attempt_units(world.repo, bucket) == Decimal("1")

    # At t=30s the sent t=0 call still occupies a 1-unit 60s window.
    one_per_min = world.spec("a1", windows=(StrictWindowSpec(bucket, 60, 1),))
    with pytest.raises(LimitDeniedError) as at_30s:
        await _strict(world.repo, attempt_id="probe-at-30s", spec=one_per_min)
    assert bucket in at_30s.value.reasons

    # At t=61s (past t=60s, well before t=90s) the 60s window must be free.
    clock.advance(31)
    admitted = await _strict(world.repo, attempt_id="probe-at-61s", spec=one_per_min)
    assert admitted.state == "reserved"

    admission = await world.repo.limits.get_admission(attempt_id)
    assert admission is not None and admission.state == "finalized"
    assert (await _admission_payload(world.repo, attempt_id))["outcome"] == "failed"


async def test_unsent_retry_after_uncertain_send_preserves_uncertain_debit_and_hold(
    world: CapacityWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unsent #d1 retry after an uncertain send refunds #d1 while keeping t=0 uncertain."""
    from polyweb.services.monitoring import _CapacityCharger

    clock = _FrozenClock(datetime(2026, 6, 1, 13, 0, 0, tzinfo=UTC))
    monkeypatch.setattr("polyweb.persistence.limit_repository.datetime", clock)

    bucket = "a2:unsent-retry-uncertain"
    spec = replace(
        world.spec("a1", windows=(StrictWindowSpec(bucket, 60, 2),)),
        pool_max_concurrency=2,
    )
    attempt_id = "retry-uncertain"
    resolved: list[tuple[str, str]] = []

    async def reserve() -> StrictReservation:
        return await world.repo.limits.reserve_strict(
            attempt_id=attempt_id,
            provider="exa",
            operation=LimitOperation.SEARCH,
            auth_mode=_KEYED,
            spec=spec,
        )

    async def settle(outcome: str) -> None:
        await world.repo.limits.settle_strict(
            attempt_id=attempt_id,
            outcome=cast(Literal["completed", "failed", "uncertain"], outcome),
        )

    async def release(reservation: Any) -> None:
        await world.repo.limits.release_strict(
            attempt_id=attempt_id,
            bucket_ids=tuple(reservation.bucket_ids),
            dispatch_id=reservation.dispatch_id,
        )

    async def resolve_dispatch(aid: str, outcome: str) -> None:
        resolved.append((aid, outcome))

    charger = _CapacityCharger(
        reserve=reserve,
        settle=settle,
        release=release,
        limits=None,
        request=None,
        resolve_dispatch=resolve_dispatch,
    )

    # t=0: initial send starts and hits a transport error (uncertain receipt).
    send1 = await charger.begin(mark_started=True)
    await charger.end(send1, error=ConnectionError("reset"), retryable=True)

    # t=30s: retry charges #d1, then caller is cancelled before sending.
    clock.advance(30)
    await charger.begin(mark_started=False)
    await charger.finalize(error=asyncio.CancelledError())

    assert len(await _rows_of(world.repo, attempt_id)) == 1
    assert await _rows_of(world.repo, f"{attempt_id}#d1") == []
    assert resolved == [(attempt_id, "uncertain")]
    admission = await world.repo.limits.get_admission(attempt_id)
    assert admission is not None and admission.state == "finalized"
    assert (await _admission_payload(world.repo, attempt_id))["outcome"] == "uncertain"

    # Uncertain parent still holds 1 pool concurrency slot.
    single_slot = replace(
        world.spec("a1", windows=(StrictWindowSpec("a2:unsent-uncertain-slot", 60, 5),)),
        pool_max_concurrency=1,
    )
    with pytest.raises(LimitDeniedError) as slot_denial:
        await _strict(world.repo, attempt_id="blocked-by-uncertain", spec=single_slot)
    assert slot_denial.value.reasons == ["pool_concurrent_cap"]


async def test_release_strict_multi_dispatch_idempotency_and_monotonic_children(
    world: CapacityWorld,
) -> None:
    """Releasing #d2 refunds only #d2, is idempotent, frees concurrency, and never reuses #d2."""
    bucket = "a2:multi-dispatch-release"
    spec = replace(
        world.spec("a1", windows=(StrictWindowSpec(bucket, 60, 10),)),
        pool_max_concurrency=1,
    )
    attempt_id = "multi_attempt"

    first = await _strict(world.repo, attempt_id=attempt_id, spec=spec)
    await _completer(first)()
    # Completed initial send cannot be refunded as parent.
    assert (
        await world.repo.limits.release_strict(attempt_id=attempt_id, bucket_ids=[bucket]) is False
    )
    assert len(await _rows_of(world.repo, attempt_id)) == 1

    # #d1 sent and completed.
    d1 = await _charger(first)()
    assert d1.dispatch_id == f"{attempt_id}#d1"
    await _completer(d1)()
    assert (
        await world.repo.limits.release_strict(
            attempt_id=attempt_id, bucket_ids=[bucket], dispatch_id=d1.dispatch_id
        )
        is False
    )

    # #d2 charged then abandoned before sending.
    d2 = await _charger(d1)()
    assert d2.dispatch_id == f"{attempt_id}#d2"
    assert (
        await world.repo.limits.release_strict(
            attempt_id=attempt_id, bucket_ids=[bucket], dispatch_id="other#d2"
        )
        is False
    )
    assert (
        await world.repo.limits.release_strict(
            attempt_id=attempt_id, bucket_ids=[bucket], dispatch_id=d2.dispatch_id
        )
        is True
    )
    # Duplicate release is idempotent; parent release remains refused.
    assert (
        await world.repo.limits.release_strict(
            attempt_id=attempt_id, bucket_ids=[bucket], dispatch_id=d2.dispatch_id
        )
        is False
    )
    assert (
        await world.repo.limits.release_strict(attempt_id=attempt_id, bucket_ids=[bucket]) is False
    )
    assert len(await _rows_of(world.repo, attempt_id)) == 1
    assert len(await _rows_of(world.repo, f"{attempt_id}#d1")) == 1
    assert await _rows_of(world.repo, f"{attempt_id}#d2") == []

    # Concurrency slot is free after #d2 release, and the next retry gets monotonic #d3.
    d3 = await _charger(d1)()
    assert d3.dispatch_id == f"{attempt_id}#d3"
    # A stale duplicate release for #d2 cannot touch #d3.
    assert (
        await world.repo.limits.release_strict(
            attempt_id=attempt_id, bucket_ids=[bucket], dispatch_id=d2.dispatch_id
        )
        is False
    )
    assert len(await _rows_of(world.repo, f"{attempt_id}#d3")) == 1
    assert await _attempt_units(world.repo, bucket) == Decimal("3")


# ----------------------------------------- expired rate-attempt purge (POLYWEBMCP-30)


async def test_purge_retains_active_longest_window_purges_unrelated_and_uses_indexes(
    world: CapacityWorld,
) -> None:
    """AC2/AC3 + P3: retain inside active 30d window, purge older & unrelated, no table scan."""
    from sqlalchemy import text

    from polyweb.persistence.limit_purge import (
        PURGE_EXPIRED_ATTEMPTS_SQL,
        _prepare_cutoff_tables,
        active_rate_window_cutoffs,
    )

    thirty_days = 2_592_000
    long_bucket = f"project:{world.a.project_id}:{world.pool_id}:search:ceiling"
    short_bucket = f"project:{world.b.project_id}:{world.pool_id}:search:ceiling"
    async with world.repo.session() as session:
        await session.execute(
            text(
                "UPDATE project_pool_allocations SET rate_window_seconds = :w "
                "WHERE project_id = :p AND pool_id = :pool"
            ),
            {"w": thirty_days, "p": str(world.a.project_id), "pool": str(world.pool_id)},
        )
        await session.execute(
            text(
                "UPDATE project_pool_allocations SET rate_window_seconds = 60 "
                "WHERE project_id = :p AND pool_id = :pool"
            ),
            {"p": str(world.b.project_id), "pool": str(world.pool_id)},
        )
        await session.commit()

    long_spec = world.spec("a1", windows=(StrictWindowSpec(long_bucket, thirty_days, 10),))
    short_spec = world.spec("b1", windows=(StrictWindowSpec(short_bucket, 60, 10),))
    long_res = await _strict(world.repo, attempt_id="purge-long-live", spec=long_spec)
    short_res = await _strict(world.repo, attempt_id="purge-short-expired", spec=short_spec)
    assert await world.repo.limits.settle_strict(attempt_id="purge-long-live", outcome="completed")
    assert await world.repo.limits.settle_strict(
        attempt_id="purge-short-expired", outcome="completed"
    )
    t0 = max(long_res.created_at, short_res.created_at)
    await world.repo.limits.record_rate_attempt(
        attempt_id="purge-long-old",
        bucket_id=long_bucket,
        provider="exa",
        auth_mode=_KEYED,
        operation=LimitOperation.SEARCH,
        window=RateWindowName.MINUTE,
        units=Decimal("1"),
        attempted_at=t0 - timedelta(days=35),
        **FIXTURE_ACTOR,
    )
    await world.repo.limits.record_rate_attempt(
        attempt_id="purge-catalog-old",
        bucket_id="exa:keyed:1m",
        provider="exa",
        auth_mode=_KEYED,
        operation=LimitOperation.SEARCH,
        window=RateWindowName.MINUTE,
        units=Decimal("1"),
        attempted_at=t0 - timedelta(days=3),
        **FIXTURE_ACTOR,
    )

    at_10d = t0 + timedelta(days=10)
    assert await world.repo.limits.purge_expired_attempts(at_10d) == 3
    assert len(await _rows_of(world.repo, "purge-long-live")) == 1
    assert await _rows_of(world.repo, "purge-short-expired") == []
    assert await _rows_of(world.repo, "purge-long-old") == []
    assert await _rows_of(world.repo, "purge-catalog-old") == []

    # Verify the exact DELETE statement uses indexes and performs no full-table SCAN.
    async with world.repo.session() as session:
        exact_cutoffs, catalog_cutoffs = await active_rate_window_cutoffs(session, at_10d)
        await _prepare_cutoff_tables(
            session, exact_cutoffs=exact_cutoffs, catalog_cutoffs=catalog_cutoffs
        )
        plan_rows = (
            await session.execute(
                text("EXPLAIN QUERY PLAN " + PURGE_EXPIRED_ATTEMPTS_SQL),
                {"now_ts": at_10d.isoformat()},
            )
        ).all()
        details = [str(row[-1]) for row in plan_rows]
    assert any(
        "SEARCH provider_rate_attempts USING INDEX provider_rate_attempts_expires_at" in line
        for line in details
    ), details
    assert not any("SCAN provider_rate_attempts" in line for line in details), details

    assert await world.repo.limits.purge_expired_attempts(t0 + timedelta(days=30, seconds=1)) == 1
    assert await _rows_of(world.repo, "purge-long-live") == []


async def test_purge_after_widening_bucket_window_still_denies_admission(
    world: CapacityWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1: widening a stable bucket from 60s to 30d then purging still denies next admission."""
    from sqlalchemy import text

    from polyweb.persistence.key_pools import KeyPoolRepository, KeyPoolValues

    t0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    clock = _FrozenClock(t0)
    monkeypatch.setattr("polyweb.persistence.limit_repository.datetime", clock)

    async with world.repo.session() as session:
        pool = await KeyPoolRepository(session).create(
            credential_id=world.credentials["a1"],
            provider_type="exa",
            created_by=world.a.actor_id,
            values=KeyPoolValues(
                label="widen-pool",
                rate_limit=1,
                rate_window_seconds=60,
                operations=frozenset({"search"}),
            ),
            project_id=world.a.project_id,
        )
        await session.commit()

    bucket = f"key-pool:{pool.id}:ceiling"
    narrow_spec = world.spec("a1", windows=(StrictWindowSpec(bucket, 60, 1),))
    await _strict(world.repo, attempt_id="widen-attempt-1", spec=narrow_spec)
    assert await world.repo.limits.settle_strict(attempt_id="widen-attempt-1", outcome="completed")

    # Widen the stable key-pool bucket from 60s to 30 days (2_592_000s) after 10 days.
    thirty_days = 2_592_000
    clock.advance(10 * 86_400)
    async with world.repo.session() as session:
        await session.execute(
            text("UPDATE key_pools SET rate_window_seconds = :w WHERE id = :id"),
            {"w": thirty_days, "id": str(pool.id)},
        )
        await session.commit()

    wide_spec = world.spec("a1", windows=(StrictWindowSpec(bucket, thirty_days, 1),))
    with pytest.raises(LimitDeniedError) as before_purge:
        await _strict(world.repo, attempt_id="widen-denied-before", spec=wide_spec)
    assert before_purge.value.reasons == [bucket]

    assert await world.repo.limits.purge_expired_attempts(clock.current) == 0
    assert len(await _rows_of(world.repo, "widen-attempt-1")) == 1

    with pytest.raises(LimitDeniedError) as after_purge:
        await _strict(world.repo, attempt_id="widen-denied-after", spec=wide_spec)
    assert after_purge.value.reasons == [bucket]

    # Once past the widened 30d window, purge removes it and admission succeeds.
    clock.advance(20 * 86_400 + 1)
    assert await world.repo.limits.purge_expired_attempts(clock.current) == 1
    admitted = await _strict(world.repo, attempt_id="widen-admitted-after-30d", spec=wide_spec)
    assert admitted.state == "reserved"


async def test_retry_charge_after_purge_and_missing_parent_still_debits(
    world: CapacityWorld,
) -> None:
    """P2: purge retains reserved parent rows, and durable fallback charges even if absent."""
    from sqlalchemy import delete

    bucket = "p2:retry-after-purge"
    spec = world.spec("a1", windows=(StrictWindowSpec(bucket, 60, 10),))
    first = await _strict(world.repo, attempt_id="p2-attempt", spec=spec)
    await _completer(first)()

    assert await world.repo.limits.purge_expired_attempts(first.created_at + timedelta(days=5)) == 0
    assert len(await _rows_of(world.repo, "p2-attempt")) == 1

    d1 = await _charger(first)()
    assert d1.dispatch_id == "p2-attempt#d1"
    assert len(await _rows_of(world.repo, "p2-attempt#d1")) == 1
    await _completer(d1)()

    # Defense-in-depth: even if parent rows were deleted out-of-band, retry still charges.
    async with world.repo.session() as session:
        await session.execute(
            delete(RateAttemptRow).where(RateAttemptRow.attempt_id == "p2-attempt")
        )
        await session.commit()
    d2 = await _charger(d1)()
    assert d2.dispatch_id == "p2-attempt#d2"
    d2_rows = await _rows_of(world.repo, "p2-attempt#d2")
    assert len(d2_rows) == 1 and d2_rows[0].bucket_id == bucket

    assert await world.repo.limits.settle_strict(attempt_id="p2-attempt", outcome="completed")
    assert await world.repo.limits.purge_expired_attempts(d2.created_at + timedelta(days=2)) == 2


async def test_purge_overflow_safe_for_huge_window_and_scheduled_in_app_lifespan(
    world: CapacityWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P3 overflow-safe cutoff + AC1 scheduled purge job runs and stops in API lifespan."""
    from sqlalchemy import text

    from polyweb.routers.api import create_app
    from polyweb.services.rate_attempt_purge import RateAttemptPurgeService

    huge_bucket = f"project:{world.a.project_id}:{world.pool_id}:search:ceiling"
    async with world.repo.session() as session:
        await session.execute(
            text(
                "UPDATE project_pool_allocations SET rate_window_seconds = :w "
                "WHERE project_id = :p AND pool_id = :pool"
            ),
            {"w": 10**15, "p": str(world.a.project_id), "pool": str(world.pool_id)},
        )
        await session.commit()

    now = datetime.now(UTC)
    await world.repo.limits.record_rate_attempt(
        attempt_id="overflow-keep",
        bucket_id=huge_bucket,
        provider="exa",
        auth_mode=_KEYED,
        operation=LimitOperation.SEARCH,
        window=RateWindowName.MINUTE,
        units=Decimal("1"),
        attempted_at=now - timedelta(days=5),
        **FIXTURE_ACTOR,
    )
    await world.repo.limits.record_rate_attempt(
        attempt_id="overflow-purge-unrelated",
        bucket_id="unrelated:bucket:1m",
        provider="exa",
        auth_mode=_KEYED,
        operation=LimitOperation.SEARCH,
        window=RateWindowName.MINUTE,
        units=Decimal("1"),
        attempted_at=now - timedelta(days=5),
        **FIXTURE_ACTOR,
    )

    assert await world.repo.limits.purge_expired_attempts(now) == 1
    assert len(await _rows_of(world.repo, "overflow-keep")) == 1
    assert await _rows_of(world.repo, "overflow-purge-unrelated") == []

    # AC1: FastAPI lifespan schedules RateAttemptPurgeService and removes expired rows.
    await world.repo.limits.record_rate_attempt(
        attempt_id="scheduled-expired",
        bucket_id="scheduled:bucket:1m",
        provider="exa",
        auth_mode=_KEYED,
        operation=LimitOperation.SEARCH,
        window=RateWindowName.MINUTE,
        units=Decimal("1"),
        attempted_at=now - timedelta(days=5),
        **FIXTURE_ACTOR,
    )
    await world.repo.limits.record_rate_attempt(
        attempt_id="scheduled-live",
        bucket_id="scheduled:bucket:1h",
        provider="exa",
        auth_mode=_KEYED,
        operation=LimitOperation.SEARCH,
        window=RateWindowName.HOUR,
        units=Decimal("1"),
        attempted_at=now,
        **FIXTURE_ACTOR,
    )
    monkeypatch.setattr(
        "polyweb.routers.api.RateAttemptPurgeService",
        lambda repo_limits: RateAttemptPurgeService(repo_limits, interval_seconds=0.02),
    )
    app = create_app([], repository=world.repo)
    async with app.router.lifespan_context(app):
        assert app.state._limits_task is not None and not app.state._limits_task.done()
        for _ in range(50):
            if not await _rows_of(world.repo, "scheduled-expired"):
                break
            await asyncio.sleep(0.02)
        assert await _rows_of(world.repo, "scheduled-expired") == []
        assert len(await _rows_of(world.repo, "scheduled-live")) == 1
    assert app.state._limits_task is None
