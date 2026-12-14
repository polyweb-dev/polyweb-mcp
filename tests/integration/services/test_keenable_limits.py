"""Keenable integration: shared pool, sync, rate, rebuild. Mock HTTP only.

Keenable slice only. Real SQLite repositories with the real Keenable catalog
records and mock-transport adapters. No vendor I/O, no live keys. Plan:
100000 shared monthly requests, 10 per second keyed, 10 per second and 1000
per hour keyless, reported credits debit native units, 402 outranks paid.
"""

import asyncio
import gc
import time
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest_asyncio
from pydantic import SecretStr

from polyweb.adapters.keenable import KeenableAdapter
from polyweb.configuration.provider_limits import provider_limit_defaults
from polyweb.models.contracts import (
    FetchRequest,
    SearchRequest,
    SearchResponse,
    UnitKind,
    UsageEvent,
    UsageOperation,
)
from polyweb.models.provider_limits import (
    AuthMode,
    CRDState,
    LimitCallContext,
    LimitDeniedError,
    LimitOperation,
    NativeUsageSnapshot,
    ProviderLimitRecord,
    UsageSyncRequest,
)
from polyweb.persistence.storage import SQLiteRepository
from polyweb.services.limits_sync import LimitSyncService
from polyweb.services.provider_limits import ProviderLimitsService
from tests.fixtures.execution import FIXTURE_ACTOR, seed_execution_project
from tests.fixtures.execution import attributed_tracked_call as tracked_call

FIXED_AT = datetime(2026, 3, 10, 12, 0, 0, tzinfo=UTC)
_KEY = SecretStr("keenable-test-secret")


def _unlink_with_retries(path: Path, *, attempts: int = 20) -> None:
    """Remove a test database after Windows releases delayed SQLite handles."""

    for attempt in range(attempts):
        try:
            path.unlink()
        except FileNotFoundError:
            return
        except PermissionError:
            if attempt == attempts - 1:
                raise
            gc.collect()
            time.sleep(0.05)
        else:
            return


@pytest_asyncio.fixture
async def repository(tmp_path: Path):
    db_path = tmp_path / "keenable-limit.db"
    repo = await SQLiteRepository.open(db_path)
    try:
        yield repo
    finally:
        await repo.close()
        for extra in (db_path, Path(f"{db_path}.migration.lock")):
            _unlink_with_retries(extra)


def _keenable_records() -> list[ProviderLimitRecord]:
    return [r for r in provider_limit_defaults() if r.provider == "keenable"]


def _pool_id() -> str:
    return "keenable:keyed:request"


def _service(repo: SQLiteRepository) -> ProviderLimitsService:
    return ProviderLimitsService(
        repo.limits,
        records=_keenable_records(),
        tier_defaults={},
        clock=lambda: FIXED_AT,
    )


def _adapter(
    handler: Callable[[httpx.Request], httpx.Response],
) -> tuple[KeenableAdapter, httpx.AsyncClient]:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=30.0)
    return KeenableAdapter(client, api_key=_KEY), client


def _search_fetch_handler(
    search_credits: object = 3, fetch_credits: object = 2
) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/search"):
            return httpx.Response(
                200,
                json={
                    "results": [{"title": "k", "url": "https://example.com/k"}],
                    "_meta": {
                        "keenable/usage": {
                            "credits": search_credits,
                            "paid": False,
                            "sku": "search.pro",
                        }
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "content": "hello world",
                "title": "Doc",
                "_meta": {
                    "keenable/usage": {
                        "credits": fetch_credits,
                        "paid": False,
                        "sku": "fetch",
                    }
                },
            },
        )

    return handler


async def _seed_full(service: ProviderLimitsService, repo: SQLiteRepository) -> None:
    await service.initialize()
    await repo.limits.apply_snapshot(
        NativeUsageSnapshot(
            pool_id=_pool_id(),
            provider="keenable",
            auth_mode=AuthMode.KEYED,
            native_unit=UnitKind.REQUEST,
            observed_at=FIXED_AT,
            remaining=Decimal("100000"),
            allowance=Decimal("100000"),
            credential_generation=0,
        )
    )


async def test_provider_view_uses_keenable_runtime_auth_mode(
    repository: SQLiteRepository,
) -> None:
    service = _service(repository)
    await service.initialize()

    service.apply_keenable_auth_mode(AuthMode.KEYLESS)
    keyless_view = await service.provider_view("keenable")
    assert keyless_view.active_auth_mode is AuthMode.KEYLESS
    assert {auth.auth_mode for auth in keyless_view.auths} == {AuthMode.KEYED, AuthMode.KEYLESS}

    service.apply_keenable_auth_mode(AuthMode.KEYED)
    keyed_view = await service.provider_view("keenable")
    assert keyed_view.active_auth_mode is AuthMode.KEYED


async def test_provider_view_keeps_catalog_fallback_without_runtime_auth_mode(
    repository: SQLiteRepository,
) -> None:
    service = _service(repository)
    await service.initialize()

    view = await service.provider_view("keenable")

    assert view.active_auth_mode is AuthMode.KEYED


async def test_search_and_fetch_reported_costs_debit_one_pool(
    repository: SQLiteRepository,
) -> None:
    service = _service(repository)
    await _seed_full(service, repository)
    adapter, client = _adapter(_search_fetch_handler(3, 2))
    try:
        search = await tracked_call(
            repository,
            adapter,
            lambda running: running.search(
                SearchRequest(project_id="00000000-0000-4000-8000-0000000000aa", query="q", limit=2)
            ),
            operation=UsageOperation.SEARCH,
            limits=service,
            attribution=await seed_execution_project(repository),
        )
        fetch = await tracked_call(
            repository,
            adapter,
            lambda running: running.fetch(
                FetchRequest(
                    project_id="00000000-0000-4000-8000-0000000000aa", url="https://example.com/k"
                )
            ),
            operation=UsageOperation.FETCH,
            limits=service,
            attribution=await seed_execution_project(repository),
        )
    finally:
        await client.aclose()
    assert search.usage is not None and search.usage.units == Decimal("3")
    assert fetch.usage is not None and fetch.usage.units == Decimal("2")
    pool = await repository.limits.get_pool(_pool_id())
    assert pool is not None and pool.remaining == Decimal("99995")
    view = await service.provider_view("keenable")
    auth = view.auth(AuthMode.KEYED)
    assert auth is not None
    search_view = next(v for v in auth.crd_views if v.operation is LimitOperation.SEARCH)
    fetch_view = next(v for v in auth.crd_views if v.operation is LimitOperation.FETCH)
    assert search_view.state is CRDState.FINITE
    assert fetch_view.state is CRDState.FINITE
    assert search_view.remaining_crd == Decimal("399980")
    assert fetch_view.remaining_crd == Decimal("399980")
    assert search_view.shared_pool_id == fetch_view.shared_pool_id == _pool_id()
    totals = await repository.limits.crd_usage_totals("keenable")
    by_op = {t.operation: t for t in totals}
    assert by_op[LimitOperation.SEARCH].normalized_crd == Decimal("12")
    assert by_op[LimitOperation.FETCH].normalized_crd == Decimal("8")
    assert by_op[LimitOperation.SEARCH].attempt_count == 1
    assert by_op[LimitOperation.FETCH].attempt_count == 1


async def test_sync_does_not_repeat_debit(repository: SQLiteRepository) -> None:
    service = _service(repository)
    await _seed_full(service, repository)
    adapter, client = _adapter(_search_fetch_handler(3, 2))
    try:
        await tracked_call(
            repository,
            adapter,
            lambda running: running.search(
                SearchRequest(project_id="00000000-0000-4000-8000-0000000000aa", query="q", limit=2)
            ),
            operation=UsageOperation.SEARCH,
            limits=service,
            attribution=await seed_execution_project(repository),
        )
        await tracked_call(
            repository,
            adapter,
            lambda running: running.fetch(
                FetchRequest(
                    project_id="00000000-0000-4000-8000-0000000000aa", url="https://example.com/k"
                )
            ),
            operation=UsageOperation.FETCH,
            limits=service,
            attribution=await seed_execution_project(repository),
        )
        before = await repository.limits.get_pool(_pool_id())
        sync = LimitSyncService(
            repository.limits, service, lambda: [adapter], clock=lambda: FIXED_AT
        )
        result = await sync.sync_provider("keenable", FIXED_AT)
        after = await repository.limits.get_pool(_pool_id())
    finally:
        await client.aclose()
    assert result.status == "synced"
    assert before is not None and after is not None
    assert after.remaining == Decimal("99995")
    assert after.remaining == before.remaining
    totals = await repository.limits.crd_usage_totals("keenable")
    assert sum(t.attempt_count for t in totals) == 2


async def test_actual_sku_cost_does_not_consume_extra_rate(
    repository: SQLiteRepository,
) -> None:
    from datetime import datetime as _dt

    from polyweb.models.provider_limits import RateWindowName

    service = _service(repository)
    await _seed_full(service, repository)
    adapter, client = _adapter(_search_fetch_handler(3, 2))
    try:
        await tracked_call(
            repository,
            adapter,
            lambda running: running.search(
                SearchRequest(project_id="00000000-0000-4000-8000-0000000000aa", query="q", limit=2)
            ),
            operation=UsageOperation.SEARCH,
            limits=service,
            attribution=await seed_execution_project(repository),
        )
    finally:
        await client.aclose()
    used = await repository.limits.count_attempts(
        "keenable:keyed:requests",
        window=RateWindowName.SECOND,
        now=_dt.now(UTC),
    )
    assert used == Decimal("1")


async def test_failures_release_funds_reservations(
    repository: SQLiteRepository,
) -> None:
    from polyweb.models.contracts import ProviderError

    service = _service(repository)
    await _seed_full(service, repository)
    admission = await service.admit(
        LimitCallContext(
            **FIXTURE_ACTOR,
            provider="keenable",
            operation=LimitOperation.SEARCH,
            auth_mode=AuthMode.KEYED,
            attempt_id="keenable-fail-1",
            requested_at=FIXED_AT,
        )
    )
    await service.record_failure(
        admission,
        ProviderError(provider="keenable", code="http_error", message="boom", retryable=True),
    )
    pool = await repository.limits.get_pool(_pool_id())
    assert pool is not None and pool.remaining == Decimal("100000")
    totals = await repository.limits.crd_usage_totals("keenable")
    assert totals == []
    admission2 = await service.admit(
        LimitCallContext(
            **FIXTURE_ACTOR,
            provider="keenable",
            operation=LimitOperation.SEARCH,
            auth_mode=AuthMode.KEYED,
            attempt_id="keenable-fail-2",
            requested_at=FIXED_AT,
        )
    )
    await service.record_success(
        admission2, SearchResponse(query="q", results=[], provider="keenable")
    )
    pool2 = await repository.limits.get_pool(_pool_id())
    assert pool2 is not None and pool2.remaining == Decimal("99999")


async def test_local_funds_denial_is_402_with_zero_vendor_calls(
    repository: SQLiteRepository,
) -> None:
    calls: list[object] = []
    service = _service(repository)
    await service.initialize()
    await repository.limits.apply_snapshot(
        NativeUsageSnapshot(
            pool_id=_pool_id(),
            provider="keenable",
            auth_mode=AuthMode.KEYED,
            native_unit=UnitKind.REQUEST,
            observed_at=FIXED_AT,
            remaining=Decimal("0"),
            allowance=Decimal("100000"),
            credential_generation=0,
        )
    )

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"results": []})

    adapter, client = _adapter(handler)
    try:
        with pytest_assert_402() as caught:
            await tracked_call(
                repository,
                adapter,
                lambda running: running.search(
                    SearchRequest(
                        project_id="00000000-0000-4000-8000-0000000000aa", query="q", limit=2
                    )
                ),
                operation=UsageOperation.SEARCH,
                limits=service,
                attribution=await seed_execution_project(repository),
            )
    finally:
        await client.aclose()
    assert caught.value.status_code == 402
    assert caught.value.error.retryable is False
    assert calls == []


class _Caught:
    value: LimitDeniedError | None = None


class pytest_assert_402:
    def __init__(self) -> None:
        self.value: LimitDeniedError

    def __enter__(self) -> "pytest_assert_402":
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> bool:
        assert isinstance(exc, LimitDeniedError)
        self.value = exc
        return True


async def test_keyless_search_and_fetch_have_independent_rate_capacity(
    repository: SQLiteRepository,
) -> None:
    """POLYWEBMCP-22 AC1+AC2: keyless search and fetch use separate per-IP buckets and bars."""
    from polyweb.models.provider_limits import RateBlock, RateScope, RateWindow, RateWindowName

    # Seed legacy v1 shared-bucket keyless rows first to verify initialize() upgrades them.
    legacy_rate = RateBlock(
        windows=[
            RateWindow(
                bucket_id="keenable:keyless:requests",
                limit=Decimal("10"),
                window=RateWindowName.SECOND,
                scope=RateScope.IP,
                source="documented_keyless",
            ),
            RateWindow(
                bucket_id="keenable:keyless:requests",
                limit=Decimal("1000"),
                window=RateWindowName.HOUR,
                scope=RateScope.IP,
                source="documented_keyless",
            ),
        ],
        published=True,
    )
    legacy_records = [
        record.model_copy(update={"rate": legacy_rate, "version": 1})
        if record.auth_mode is AuthMode.KEYLESS
        else record
        for record in _keenable_records()
    ]
    await repository.limits.seed_records(legacy_records)

    service = _service(repository)
    await service.initialize()

    # Exhaust keyless search per-second capacity (10/s).
    for index in range(10):
        await service.admit(
            LimitCallContext(
                **FIXTURE_ACTOR,
                provider="keenable",
                operation=LimitOperation.SEARCH,
                auth_mode=AuthMode.KEYLESS,
                attempt_id=f"keenable-kl-s-{index}",
                requested_at=FIXED_AT,
            )
        )
    try:
        await service.admit(
            LimitCallContext(
                **FIXTURE_ACTOR,
                provider="keenable",
                operation=LimitOperation.SEARCH,
                auth_mode=AuthMode.KEYLESS,
                attempt_id="keenable-kl-s-denied",
                requested_at=FIXED_AT,
            )
        )
        raise AssertionError("11th keyless search must be denied on search bucket")
    except LimitDeniedError as exc:
        assert exc.status_code == 429

    # Keyless fetch stays unaffected and has its own independent 10/s and 1000/h windows.
    for index in range(2):
        fetch_adm = await service.admit(
            LimitCallContext(
                **FIXTURE_ACTOR,
                provider="keenable",
                operation=LimitOperation.FETCH,
                auth_mode=AuthMode.KEYLESS,
                attempt_id=f"keenable-kl-f-{index}",
                requested_at=FIXED_AT,
            )
        )
        assert fetch_adm.attempt_id == f"keenable-kl-f-{index}"

    view = await service.provider_view("keenable")
    keyless_auth = view.auth(AuthMode.KEYLESS)
    keyed_auth = view.auth(AuthMode.KEYED)
    assert keyless_auth is not None and keyed_auth is not None
    assert keyed_auth.rate_progress == []
    bars = {bar.bucket_id: bar for bar in keyless_auth.rate_progress}
    assert set(bars) == {"keenable:keyless:search:requests", "keenable:keyless:fetch:requests"}
    assert bars["keenable:keyless:search:requests"].operation is LimitOperation.SEARCH
    assert bars["keenable:keyless:search:requests"].remaining == Decimal("990")
    assert bars["keenable:keyless:fetch:requests"].operation is LimitOperation.FETCH
    assert bars["keenable:keyless:fetch:requests"].remaining == Decimal("998")

    # Exhausting the remaining 8 keyless fetch per-second slots denies the 11th fetch.
    for index in range(2, 10):
        await service.admit(
            LimitCallContext(
                **FIXTURE_ACTOR,
                provider="keenable",
                operation=LimitOperation.FETCH,
                auth_mode=AuthMode.KEYLESS,
                attempt_id=f"keenable-kl-f-{index}",
                requested_at=FIXED_AT,
            )
        )
    try:
        await service.admit(
            LimitCallContext(
                **FIXTURE_ACTOR,
                provider="keenable",
                operation=LimitOperation.FETCH,
                auth_mode=AuthMode.KEYLESS,
                attempt_id="keenable-kl-f-denied",
                requested_at=FIXED_AT,
            )
        )
        raise AssertionError("11th keyless fetch must be denied on fetch bucket")
    except LimitDeniedError as exc:
        assert exc.status_code == 429

    keyed = await service.admit(
        LimitCallContext(
            **FIXTURE_ACTOR,
            provider="keenable",
            operation=LimitOperation.SEARCH,
            auth_mode=AuthMode.KEYED,
            attempt_id="keenable-keyed-still-ok",
            requested_at=FIXED_AT,
        )
    )
    assert keyed.attempt_id == "keenable-keyed-still-ok"


async def test_paid_402_survives_rebuild(repository: SQLiteRepository) -> None:
    def paid(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "results": [{"title": "k", "url": "https://example.com/k"}],
                "_meta": {"keenable/usage": {"credits": 2, "paid": True, "sku": "search.pro"}},
            },
        )

    def denied(request: httpx.Request) -> httpx.Response:
        return httpx.Response(402, json={"error": "HTTP 402"})

    first_client = httpx.AsyncClient(transport=httpx.MockTransport(paid), timeout=30.0)
    try:
        first = KeenableAdapter(first_client, api_key=_KEY)
        await tracked_call(
            repository,
            first,
            lambda running: running.search(
                SearchRequest(
                    project_id="00000000-0000-4000-8000-0000000000aa", query="paid", limit=2
                )
            ),
            operation=UsageOperation.SEARCH,
            attribution=await seed_execution_project(repository),
        )
        assert first._paid_spend == Decimal("2")
        fail_client = httpx.AsyncClient(transport=httpx.MockTransport(denied), timeout=30.0)
        try:
            failing = KeenableAdapter(fail_client, api_key=_KEY)
            failing._allowance_spend = first._allowance_spend
            failing._paid_spend = first._paid_spend
            failing._paid_usage_seen = True
            try:
                await tracked_call(
                    repository,
                    failing,
                    lambda running: running.search(
                        SearchRequest(
                            project_id="00000000-0000-4000-8000-0000000000aa", query="q", limit=2
                        )
                    ),
                    operation=UsageOperation.SEARCH,
                    attribution=await seed_execution_project(repository),
                )
                raise AssertionError("402 must raise")
            except Exception:
                pass
            assert (await failing.quota()).remaining == Decimal("0")
        finally:
            await fail_client.aclose()
        rebuilt_client = httpx.AsyncClient(timeout=30.0)
        try:
            rebuilt = KeenableAdapter(rebuilt_client, api_key=_KEY)
            await rebuilt.hydrate_quota(repository)
        finally:
            await rebuilt_client.aclose()
    finally:
        await first_client.aclose()
    assert (await rebuilt.quota()).remaining == Decimal("0")
    assert rebuilt._paid_usage_seen is True


async def test_concurrent_search_fetch_share_pool_and_rate(
    repository: SQLiteRepository,
) -> None:
    service = _service(repository)
    await service.initialize()
    await repository.limits.apply_snapshot(
        NativeUsageSnapshot(
            pool_id=_pool_id(),
            provider="keenable",
            auth_mode=AuthMode.KEYED,
            native_unit=UnitKind.REQUEST,
            observed_at=FIXED_AT,
            remaining=Decimal("100000"),
            allowance=Decimal("100000"),
            credential_generation=0,
        )
    )

    async def admit(op: LimitOperation, attempt: str):
        try:
            return await service.admit(
                LimitCallContext(
                    **FIXTURE_ACTOR,
                    provider="keenable",
                    operation=op,
                    auth_mode=AuthMode.KEYED,
                    attempt_id=attempt,
                    requested_at=FIXED_AT,
                )
            )
        except LimitDeniedError as exc:
            return exc

    results = await asyncio.gather(
        *[admit(LimitOperation.SEARCH, f"keenable-cc-{i}") for i in range(9)],
        admit(LimitOperation.FETCH, "keenable-cc-fetch"),
    )
    assert all(not isinstance(r, LimitDeniedError) for r in results)
    try:
        await service.admit(
            LimitCallContext(
                **FIXTURE_ACTOR,
                provider="keenable",
                operation=LimitOperation.SEARCH,
                auth_mode=AuthMode.KEYED,
                attempt_id="keenable-cc-last",
                requested_at=FIXED_AT,
            )
        )
        raise AssertionError("shared rate bucket must deny the eleventh call")
    except LimitDeniedError as exc:
        assert exc.status_code == 429


async def test_stale_generation_cannot_replace_newer_snapshot(
    repository: SQLiteRepository,
) -> None:
    service = _service(repository)
    await service.initialize()
    await service.credential_changed("keenable")
    assert (
        await repository.limits.apply_snapshot(
            NativeUsageSnapshot(
                pool_id=_pool_id(),
                provider="keenable",
                auth_mode=AuthMode.KEYED,
                native_unit=UnitKind.REQUEST,
                observed_at=FIXED_AT,
                remaining=Decimal("99990"),
                allowance=Decimal("100000"),
                credential_generation=0,
            )
        )
        is False
    )


async def test_rebuild_restores_counters_and_paid_before_402(
    repository: SQLiteRepository,
) -> None:
    from polyweb.models.contracts import UsageStatus

    now = datetime.now(UTC)
    await repository.record_usage(
        UsageEvent(
            provider="keenable",
            operation=UsageOperation.SEARCH,
            units=Decimal("3"),
            unit_kind=UnitKind.CREDIT,
            display_unit="credits",
            observed_at=now,
            status=UsageStatus.SUCCESS,
            metadata={"paid": False},
        ),
        attribution=await seed_execution_project(repository),
    )
    await repository.record_usage(
        UsageEvent(
            provider="keenable",
            operation=UsageOperation.FETCH,
            units=Decimal("2"),
            unit_kind=UnitKind.CREDIT,
            display_unit="credits",
            observed_at=now,
            status=UsageStatus.SUCCESS,
            metadata={"paid": True},
        ),
        attribution=await seed_execution_project(repository),
    )
    from polyweb.models.contracts import QuotaSnapshot, QuotaSource

    await repository.record_quota(
        QuotaSnapshot(
            provider="keenable",
            source=QuotaSource.OBSERVED,
            remaining=Decimal("0"),
            limit=Decimal("100000"),
            observed_at=now,
            unit_kind=UnitKind.CREDIT,
            display_unit="credits",
        )
    )
    client = httpx.AsyncClient(timeout=30.0)
    try:
        rebuilt = KeenableAdapter(client, api_key=_KEY)
        await rebuilt.hydrate_quota(repository)
        snapshot = await rebuilt.usage_snapshot(
            UsageSyncRequest(provider="keenable", auth_mode=AuthMode.KEYED, observed_at=now)
        )
    finally:
        await client.aclose()
    assert rebuilt._allowance_spend == Decimal("3")
    assert rebuilt._paid_spend == Decimal("2")
    assert rebuilt._hard_exhausted is True
    assert snapshot is not None and snapshot.remaining == Decimal("0")


async def test_keyless_snapshot_is_none_and_keyed_views_share_pool(
    repository: SQLiteRepository,
) -> None:
    service = _service(repository)
    await _seed_full(service, repository)
    view = await service.provider_view("keenable")
    assert len(view.auths) == 2
    keyed = view.auth(AuthMode.KEYED)
    keyless = view.auth(AuthMode.KEYLESS)
    assert keyed is not None and keyless is not None
    assert all(v.state is CRDState.FINITE for v in keyed.crd_views)
    assert all(v.state is CRDState.UNMETERED for v in keyless.crd_views)
    assert keyed.crd_views[0].shared_pool_id == keyed.crd_views[1].shared_pool_id
    client = httpx.AsyncClient(timeout=30.0)
    try:
        keyless_adapter = KeenableAdapter(client)
        assert (
            await keyless_adapter.usage_snapshot(
                UsageSyncRequest(
                    provider="keenable", auth_mode=AuthMode.KEYLESS, observed_at=FIXED_AT
                )
            )
            is None
        )
    finally:
        await client.aclose()


async def test_vendor_429_preserves_budget_without_zero(
    repository: SQLiteRepository,
) -> None:
    service = _service(repository)
    await _seed_full(service, repository)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"error": "HTTP 429"})

    adapter, client = _adapter(handler)
    try:
        with pytest_assert_429() as caught:
            await tracked_call(
                repository,
                adapter,
                lambda running: running.search(
                    SearchRequest(
                        project_id="00000000-0000-4000-8000-0000000000aa", query="q", limit=2
                    )
                ),
                operation=UsageOperation.SEARCH,
                attribution=await seed_execution_project(repository),
            )
    finally:
        await client.aclose()
    assert caught.value.error.retryable is True
    pool = await repository.limits.get_pool(_pool_id())
    assert pool is not None and pool.remaining == Decimal("100000")


class pytest_assert_429:
    def __init__(self) -> None:
        self.value: Exception

    def __enter__(self) -> "pytest_assert_429":
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> bool:
        assert exc is not None
        self.value = exc
        return True


# ----------------------------- POLYWEBMCP-27: organization creation-day reset


async def test_manual_billing_period_drives_keenable_hydration_and_402_lift(
    repository: SQLiteRepository,
) -> None:
    """POLYWEBMCP-27 AC1+AC2: manual billing period sets org reset day, clamping, and 402 lift."""
    from datetime import date
    from uuid import uuid4

    from polyweb.infrastructure.secrets import ProviderName
    from polyweb.models.contracts import ManualQuotaUpdate, UsageStatus
    from polyweb.models.provider_limits import ProviderObservationScope
    from polyweb.services.manual_quota import persist_manual_quota
    from polyweb.services.monitoring import effective_quota
    from polyweb.services.provider_runtime import prepare_adapter_quota

    attribution = await seed_execution_project(repository)
    for ts, units in (
        (datetime(2026, 3, 10, 12, tzinfo=UTC), Decimal("5")),
        (datetime(2026, 3, 20, 12, tzinfo=UTC), Decimal("3")),
        (datetime(2026, 4, 2, 12, tzinfo=UTC), Decimal("2")),
        (datetime(2026, 4, 20, 12, tzinfo=UTC), Decimal("4")),
    ):
        await repository.record_usage(
            UsageEvent(
                provider="keenable",
                operation=UsageOperation.SEARCH,
                units=units,
                unit_kind=UnitKind.CREDIT,
                display_unit="credits",
                observed_at=ts,
                status=UsageStatus.SUCCESS,
                metadata={"paid": False},
            ),
            attribution=attribution,
        )
    await persist_manual_quota(
        repository,
        ProviderName.KEENABLE,
        ManualQuotaUpdate(
            billing_start=date(2026, 3, 15),
            billing_end=date(2026, 4, 15),
            allowance=Decimal("100000"),
            current_usage=Decimal("0"),
        ),
        datetime(2026, 3, 15, 0, tzinfo=UTC),
    )

    now = [datetime(2026, 4, 5, 12, tzinfo=UTC)]
    service = ProviderLimitsService(
        repository.limits, records=_keenable_records(), tier_defaults={}, clock=lambda: now[0]
    )
    await service.initialize()
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(402, json={"error": "HTTP 402"})),
        timeout=30.0,
    )
    try:
        # Cycle 1 hydration (Apr 5): counts Mar 20 + Apr 2; Cycle 2 (May 5) rolls past billing_end.
        apr_a = KeenableAdapter(
            client, api_key=_KEY, clock=lambda: datetime(2026, 4, 5, 12, tzinfo=UTC)
        )
        await apr_a.hydrate_quota(repository)
        assert (await apr_a.quota()).remaining == Decimal("99995")
        assert (await apr_a.quota()).reset_at == datetime(2026, 4, 15, 0, tzinfo=UTC)

        may_a = KeenableAdapter(
            client, api_key=_KEY, clock=lambda: datetime(2026, 5, 5, 12, tzinfo=UTC)
        )
        await may_a.hydrate_quota(repository)
        assert (await may_a.quota()).remaining == Decimal("99996")
        assert (await may_a.quota()).reset_at == datetime(2026, 5, 15, 0, tzinfo=UTC)

        # Day-31 clamping via scoped prepare_adapter_quota (Jan 31..Feb 28 -> Mar 31 -> Apr 30).
        cred_id = uuid4()
        scope = ProviderObservationScope(credential_id=cred_id, credential_generation=1)
        await repository.set_runtime_setting(
            f"manual_quota:keenable#cred:{cred_id}",
            {
                "billing_start": "2026-01-31",
                "billing_end": "2026-02-28",
                "allowance": "100000",
                "current_usage": "0",
                "note": None,
                "updated_at": "2026-01-31T00:00:00+00:00",
                "credential_id": str(cred_id),
            },
        )
        for check_at, expected_reset in (
            (datetime(2026, 3, 10, 12, tzinfo=UTC), datetime(2026, 3, 31, 0, tzinfo=UTC)),
            (datetime(2026, 4, 10, 12, tzinfo=UTC), datetime(2026, 4, 30, 0, tzinfo=UTC)),
        ):
            clamped = KeenableAdapter(client, api_key=_KEY, clock=lambda ts=check_at: ts)
            await prepare_adapter_quota(clamped, repository, None, auth_mode="api_key", scope=scope)
            assert (await clamped.quota()).reset_at == expected_reset

        # Keyed 402 on Mar 20 stays blocked across Apr 1 and lifts at Apr 15 00:00 UTC.
        now[0] = datetime(2026, 3, 20, 12, tzinfo=UTC)
        blocked_adapter = KeenableAdapter(client, api_key=_KEY, reset_day=15, clock=lambda: now[0])
        try:
            await tracked_call(
                repository,
                blocked_adapter,
                lambda r: r.search(
                    SearchRequest(
                        project_id="00000000-0000-4000-8000-0000000000aa", query="q", limit=1
                    )
                ),
                operation=UsageOperation.SEARCH,
                limits=service,
                attribution=attribution,
            )
            raise AssertionError("expected 402")
        except Exception:
            pass
        pool = await repository.limits.get_pool(_pool_id())
        assert pool is not None and (pool.source, pool.remaining, pool.reset_at) == (
            "vendor_402",
            Decimal("0"),
            datetime(2026, 4, 15, 0, tzinfo=UTC),
        )

        # April 1: admission denied, local estimate cannot clear 402, effective_quota stays 0.
        now[0] = datetime(2026, 4, 1, 12, tzinfo=UTC)
        with pytest_assert_402() as denied:
            await service.admit(
                LimitCallContext(
                    **FIXTURE_ACTOR,
                    provider="keenable",
                    operation=LimitOperation.SEARCH,
                    auth_mode=AuthMode.KEYED,
                    attempt_id="keenable-apr1-blocked",
                    requested_at=now[0],
                )
            )
        assert denied.value.status_code == 402
        await repository.limits.apply_snapshot(
            NativeUsageSnapshot(
                pool_id=_pool_id(),
                provider="keenable",
                auth_mode=AuthMode.KEYED,
                native_unit=UnitKind.REQUEST,
                observed_at=now[0],
                source="local_ledger",
                remaining=Decimal("100000"),
                allowance=Decimal("100000"),
                reset_at=datetime(2026, 5, 1, 0, tzinfo=UTC),
                credential_generation=0,
            )
        )
        still = await repository.limits.get_pool(_pool_id())
        assert still is not None and (still.source, still.remaining) == ("vendor_402", Decimal("0"))
        assert (await effective_quota(repository, "keenable", now=now[0])).remaining == Decimal("0")

        # April 15 00:00 UTC: routing, admission, and provider_view all lift cleanly.
        now[0] = datetime(2026, 4, 15, 0, tzinfo=UTC)
        eq_lifted = await effective_quota(repository, "keenable", now=now[0])
        assert eq_lifted is not None and eq_lifted.remaining is None
        assert eq_lifted.metadata.get("free_zero_expired") is True
        admitted = await service.admit(
            LimitCallContext(
                **FIXTURE_ACTOR,
                provider="keenable",
                operation=LimitOperation.SEARCH,
                auth_mode=AuthMode.KEYED,
                attempt_id="keenable-apr15-admitted",
                requested_at=now[0],
            )
        )
        assert admitted.attempt_id == "keenable-apr15-admitted"
        keyed_view = (await service.provider_view("keenable")).auth(AuthMode.KEYED)
        assert keyed_view is not None and keyed_view.aggregate_pool is not None
        assert keyed_view.aggregate_pool.remaining == Decimal("100000")
        assert keyed_view.aggregate_pool.reset_at == datetime(2026, 5, 15, 0, tzinfo=UTC)
    finally:
        await client.aclose()


async def test_keyed_and_keyless_credentials_admit_on_independent_rails(
    repository: SQLiteRepository,
) -> None:
    """POLYWEBMCP-32: keyed and keyless credentials keep separate rails across admission APIs."""

    from uuid import UUID

    from polyweb.models.projects import DEFAULT_INSTALLATION_ACCOUNT_ID as ACC_ID
    from polyweb.models.projects import CredentialOwnerScope as Scope
    from polyweb.persistence.credentials import CredentialRepository

    service = _service(repository)
    await service.initialize()
    project = await seed_execution_project(repository)
    async with repository.session() as session:
        creds = CredentialRepository(session)
        k_cred = await creds.insert_credential(
            account_id=ACC_ID,
            provider_type="keenable",
            owner_scope=Scope.PROJECT,
            owner_project_id=project.project_id,
            label="keyed",
            auth_mode="api_key",
            created_by=project.actor_id,
        )
        kl_cred = await creds.insert_credential(
            account_id=ACC_ID,
            provider_type="keenable",
            owner_scope=Scope.SYSTEM,
            owner_project_id=None,
            owner_user_id=project.actor_id,
            label="public",
            auth_mode="keyless",
            created_by=project.actor_id,
        )
        await session.commit()
    k_id, kl_id = k_cred.id, kl_cred.id
    k_pool = f"{_pool_id()}#cred:{k_id}"

    async def _snap(remaining: str, *, at: datetime = FIXED_AT, source: str = "vendor_api") -> None:
        await repository.limits.apply_snapshot(
            NativeUsageSnapshot(
                pool_id=k_pool,
                provider="keenable",
                auth_mode=AuthMode.KEYED,
                native_unit=UnitKind.REQUEST,
                observed_at=at,
                source=source,
                remaining=Decimal(remaining),
                allowance=Decimal("100000"),
                credential_generation=1,
            )
        )

    def _ctx(
        op: LimitOperation, mode: AuthMode, aid: str, cid: UUID, at: datetime = FIXED_AT
    ) -> LimitCallContext:
        return LimitCallContext(
            **FIXTURE_ACTOR,
            provider="keenable",
            operation=op,
            auth_mode=mode,
            attempt_id=aid,
            requested_at=at,
            credential_id=cid,
        )

    await _snap("100000")
    service.apply_keenable_auth_mode(AuthMode.KEYED, credential_id=k_id)
    service.apply_keenable_auth_mode(AuthMode.KEYLESS, credential_id=kl_id)
    assert (service.keenable_auth_mode(k_id), service.keenable_auth_mode(kl_id)) == (
        AuthMode.KEYED,
        AuthMode.KEYLESS,
    )

    for idx in range(9):
        op = LimitOperation.SEARCH if idx % 2 == 0 else LimitOperation.FETCH
        adm = await service.admit(_ctx(op, AuthMode.KEYED, f"k-{idx}", k_id))
        assert (adm.auth_mode, adm.pool_id) == (AuthMode.KEYED, k_pool)
        assert [r.bucket_id for r in adm.rate_reservations] == [
            f"keenable:keyed:requests#cred:{k_id}"
        ]
    tenth = await service.admit_attempt(
        _ctx(LimitOperation.FETCH, AuthMode.KEYED, "k-10", k_id), None
    )
    assert tenth.admission is not None and tenth.admission.auth_mode is AuthMode.KEYED
    with pytest_assert_429() as keyed_429:
        await service.admit(_ctx(LimitOperation.SEARCH, AuthMode.KEYED, "k-11", k_id))
    assert isinstance(keyed_429.value, LimitDeniedError) and keyed_429.value.status_code == 429

    for idx in range(10):
        kl = await service.admit(_ctx(LimitOperation.SEARCH, AuthMode.KEYLESS, f"kl-{idx}", kl_id))
        assert (kl.auth_mode, kl.pool_id) == (AuthMode.KEYLESS, None)
        assert {r.bucket_id for r in kl.rate_reservations} == {
            f"keenable:keyless:search:requests#cred:{kl_id}"
        }
    with pytest_assert_429() as kl_429:
        await service.admit(_ctx(LimitOperation.SEARCH, AuthMode.KEYLESS, "kl-11", kl_id))
    assert isinstance(kl_429.value, LimitDeniedError) and kl_429.value.status_code == 429

    await _snap("0", at=FIXED_AT.replace(second=1), source="vendor_402")
    with pytest_assert_402() as keyed_402:
        await service.admit(
            _ctx(LimitOperation.FETCH, AuthMode.KEYED, "k-402", k_id, FIXED_AT.replace(second=2))
        )
    assert keyed_402.value.status_code == 402
    kl_f = await service.admit_attempt(
        _ctx(LimitOperation.FETCH, AuthMode.KEYED, "kl-f-1", kl_id), None
    )
    assert kl_f.admission is not None and (kl_f.admission.auth_mode, kl_f.admission.pool_id) == (
        AuthMode.KEYLESS,
        None,
    )
    assert {r.bucket_id for r in kl_f.admission.rate_reservations} == {
        f"keenable:keyless:fetch:requests#cred:{kl_id}"
    }

    view = await service.provider_view("keenable")
    assert view.active_auth_mode is AuthMode.KEYED
    assert (
        await service.provider_view("keenable", credential_id=kl_id)
    ).active_auth_mode is AuthMode.KEYLESS
    k_auth, kl_auth = view.auth(AuthMode.KEYED), view.auth(AuthMode.KEYLESS)
    assert k_auth is not None and kl_auth is not None and k_auth.rate_progress == []
    bars = {bar.bucket_id: bar for bar in kl_auth.rate_progress}
    assert (
        bars["keenable:keyless:search:requests"].remaining,
        bars["keenable:keyless:fetch:requests"].remaining,
    ) == (
        Decimal("990"),
        Decimal("999"),
    )
