"""Native funds hold past the admission lease: real SQLite transactions.

Regression for the TLC counterexample of ``NativeFundsCapRespected`` in
``formal/tla/execution/ExecutionBudgetFailover.tla``: a dispatched call whose 300-second
admission lease elapses before it settles must keep holding its native funds,
because ``finalize()`` still debits it. Only settlement or an explicit release
frees the balance. No vendor I/O.
"""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
import pytest_asyncio

from polyweb.configuration.provider_limits import provider_limit_defaults
from polyweb.models.contracts import UnitKind
from polyweb.models.provider_limits import (
    AuthMode,
    LimitAdmission,
    LimitDebit,
    LimitDeniedError,
    LimitHistoryQuery,
    LimitOperation,
    NativePool,
    NativeUsageSnapshot,
    ProviderLimitRecord,
    RateReservation,
    RateWindowName,
)
from polyweb.persistence.limit_repository import LimitRepository
from polyweb.persistence.storage import SQLiteRepository
from tests.fixtures.database_lifecycle import unlink_with_retries
from tests.fixtures.execution import FIXTURE_ACTOR

T0 = datetime(2026, 3, 10, 12, 0, 0, tzinfo=UTC)
LEASE = timedelta(seconds=300)
POOL_ID = "tavily:keyed:credit"


@pytest_asyncio.fixture
async def limits_repo(tmp_path: Path):
    db_path = tmp_path / "native-funds-lease.db"
    repo = await SQLiteRepository.open(db_path)
    try:
        yield repo.limits
    finally:
        await repo.close()
        for extra in (db_path, Path(f"{db_path}.migration.lock")):
            unlink_with_retries(extra)


async def _seed_one_credit(repo: LimitRepository) -> ProviderLimitRecord:
    defaults = [r for r in provider_limit_defaults() if r.provider == "tavily"]
    await repo.seed_records(defaults)
    await repo.ensure_pool(
        NativePool(
            pool_id=POOL_ID,
            provider="tavily",
            auth_mode=AuthMode.KEYED,
            native_unit=UnitKind.CREDIT,
            source="vendor_api",
        )
    )
    await repo.apply_snapshot(
        NativeUsageSnapshot(
            pool_id=POOL_ID,
            provider="tavily",
            auth_mode=AuthMode.KEYED,
            native_unit=UnitKind.CREDIT,
            observed_at=T0,
            remaining=Decimal("1"),
            allowance=Decimal("1000"),
            credential_generation=0,
        )
    )
    return next(
        r
        for r in defaults
        if r.operation is LimitOperation.SEARCH and r.auth_mode is AuthMode.KEYED
    )


def _admission(attempt: str, at: datetime) -> LimitAdmission:
    return LimitAdmission(
        **FIXTURE_ACTOR,
        attempt_id=attempt,
        provider="tavily",
        operation=LimitOperation.SEARCH,
        auth_mode=AuthMode.KEYED,
        pool_id=POOL_ID,
        reserved_crd=Decimal("8"),
        reserved_native=Decimal("1"),
        created_at=at,
        expires_at=at + LEASE,
        rate_reservations=[
            RateReservation(
                bucket_id="tavily:keyed:search:requests",
                window=RateWindowName.MINUTE,
                units=Decimal("1"),
            )
        ],
    )


def _debit(attempt: str) -> LimitDebit:
    return LimitDebit(
        attempt_id=attempt,
        provider="tavily",
        operation=LimitOperation.SEARCH,
        auth_mode=AuthMode.KEYED,
        pool_id=POOL_ID,
        outcome="success",
        native_units=Decimal("1"),
        crd_debit=Decimal("8"),
        reason="local_success",
    )


def _at(instant: datetime) -> Callable[[], datetime]:
    return lambda: instant


async def _remaining(repo: LimitRepository) -> Decimal | None:
    pool = await repo.get_pool(POOL_ID)
    assert pool is not None
    return pool.remaining


async def test_expired_but_unsettled_admission_keeps_its_native_hold(limits_repo) -> None:
    """A dispatched call past its lease still holds the funds it will debit."""

    record = await _seed_one_credit(limits_repo)
    t0 = T0 + timedelta(minutes=1)
    await limits_repo.reserve(_admission("lease-a", t0), record=record, clock=_at(t0))

    # The clock passes A's lease while A's vendor call is still in flight.
    late = t0 + timedelta(seconds=301)
    with pytest.raises(LimitDeniedError) as denied:
        await limits_repo.reserve(_admission("lease-b", late), record=record, clock=_at(late))
    assert denied.value.status_code == 402

    # A settles late and debits the one credit; a retried finalize is a no-op.
    assert await limits_repo.finalize(_debit("lease-a")) is True
    assert await _remaining(limits_repo) == Decimal("0")
    assert await limits_repo.finalize(_debit("lease-a")) is False
    assert await _remaining(limits_repo) == Decimal("0")
    page = await limits_repo.list_history(LimitHistoryQuery(provider="tavily", limit=50))
    debits = [e for e in page.events if e.local_attempt_id == "lease-a" and e.reason != "release"]
    assert len(debits) == 1
    assert debits[0].detail["clamped"] is False


async def test_explicit_release_of_an_expired_admission_frees_the_balance(
    limits_repo,
) -> None:
    """Only an explicit release (or settlement) returns the held funds."""

    record = await _seed_one_credit(limits_repo)
    t0 = T0 + timedelta(minutes=1)
    await limits_repo.reserve(_admission("lease-a", t0), record=record, clock=_at(t0))

    late = t0 + timedelta(seconds=301)
    with pytest.raises(LimitDeniedError):
        await limits_repo.reserve(_admission("lease-b", late), record=record, clock=_at(late))

    assert await limits_repo.release("lease-a", "definite_failure") is True
    admitted = await limits_repo.reserve(
        _admission("lease-b2", late), record=record, clock=_at(late)
    )
    assert admitted.attempt_id == "lease-b2"
    assert await limits_repo.finalize(_debit("lease-b2")) is True
    assert await _remaining(limits_repo) == Decimal("0")
    assert await limits_repo.finalize(_debit("lease-a")) is False
    assert await _remaining(limits_repo) == Decimal("0")
