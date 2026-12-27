"""Durable settings freshness remains independent of request telemetry traffic."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import func, select

from polyweb.adapters.base import ProviderAdapter
from polyweb.configuration.provider_config import ProviderConfig, ProviderConfigError
from polyweb.infrastructure.resilience import ProviderOperationError
from polyweb.models.contracts import (
    QuotaSnapshot,
    QuotaSource,
    UnitKind,
    UsageEvent,
    UsageOperation,
)
from polyweb.models.provider_limits import AuthMode, UsageSyncRequest
from polyweb.persistence.storage import SQLiteRepository, UsageEventRow
from polyweb.services.execution import ExecutionError, ExecutionService
from polyweb.services.provider_runtime import (
    clear_config_cache,
    effective_config_for_name,
    routing_policy,
)
from tests.fixtures.a2_execution import ExecutionWorld, PoolSpec, build_execution_world
from tests.fixtures.execution import seed_execution_project


async def _direct_commit(repository: SQLiteRepository, key: str, value: Any) -> None:
    """An independent process writes the existing settings table, without notifications."""

    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); "
        "c.execute('UPDATE runtime_settings SET value_json=? WHERE key=?', "
        "(sys.argv[3],sys.argv[2])); c.commit(); "
        "c.execute('PRAGMA wal_checkpoint(TRUNCATE)'); c.close()",
        str(repository.database_path),
        key,
        json.dumps(value),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=15)
    assert process.returncode == 0, stderr.decode()


@pytest.mark.parametrize("key", ["provider.exa", "routing"])
async def test_cross_process_setting_race_amid_usage_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    repository = await SQLiteRepository.open(tmp_path / "settings-race.db")
    try:
        attribution = await seed_execution_project(repository)
        initial = (
            {"config": {"enable_mask": 7, "support_mask": 7, "priority": 100}}
            if key == "provider.exa"
            else {"fallback_policy": "chained"}
        )
        changed = (
            {"config": {"enable_mask": 0, "support_mask": 7, "priority": 100}}
            if key == "provider.exa"
            else {"fallback_policy": "first_only"}
        )
        await repository.set_runtime_setting(key, initial)
        original = repository.get_runtime_setting
        reads = 0

        async def read_with_traffic(setting: str) -> Any:
            nonlocal reads
            value = await original(setting)
            if setting == key:
                reads += 1
                await repository.record_usage(
                    UsageEvent(
                        provider="exa",
                        operation=UsageOperation.SEARCH,
                        units=0,
                        observed_at=datetime.now(UTC),
                    ),
                    attribution=attribution,
                )
                if reads == 1:
                    await _direct_commit(repository, key, changed)
            return value

        monkeypatch.setattr(repository, "get_runtime_setting", read_with_traffic)

        async def observed() -> int | str:
            if key == "provider.exa":
                return (await effective_config_for_name(repository, "exa", strict=True)).enable_mask
            return (await routing_policy(repository)).fallback_policy.value

        expected = 0 if key == "provider.exa" else "first_only"
        assert await observed() == expected
        assert reads == 2, "retry the settings race, not unrelated usage commits"
        assert await observed() == expected
        assert reads == 2, "a fresh durable value should validate the cached result"
        async with repository.session() as session:
            assert await session.scalar(select(func.count()).select_from(UsageEventRow)) == 2

        # An already cached value must also observe an external re-enable/policy change.
        await _direct_commit(repository, key, initial)
        assert await observed() == (7 if key == "provider.exa" else "chained")
        assert reads == 3
    finally:
        clear_config_cache(repository)
        await repository.close()


async def test_real_settings_churn_still_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = await SQLiteRepository.open(tmp_path / "settings-churn.db")
    try:
        await repository.set_runtime_setting(
            "provider.exa", {"config": {"enable_mask": 7, "support_mask": 7}}
        )
        original = repository.get_runtime_setting
        reads = 0

        async def changing_setting(key: str) -> Any:
            nonlocal reads
            value = await original(key)
            reads += 1
            await repository.set_runtime_setting(
                key,
                {"config": {"enable_mask": 0 if reads % 2 else 7, "support_mask": 7}},
            )
            return value

        monkeypatch.setattr(repository, "get_runtime_setting", changing_setting)
        with pytest.raises(ProviderConfigError, match="changed repeatedly"):
            await effective_config_for_name(repository, "exa", strict=True)
        assert reads == 8
    finally:
        clear_config_cache(repository)
        await repository.close()


# ------------------------------------------- adapter quota state at build time
#
# TASK-000070: ``ExecutionService._lease_adapter`` builds one adapter per
# credential and configuration. Each newly built adapter must start from the
# saved quota settings and the key's recorded usage, not from zero. These tests
# drive the real lease/build path over a real SQLite repository.


def _resolved(world: ExecutionWorld, label: str, *, auth_mode: str = "api_key") -> Any:
    from polyweb.models.credentials import CredentialOperation
    from polyweb.services.credentials import ResolvedCredential

    seeded = world.credentials[label]
    return ResolvedCredential(
        credential_id=seeded.credential_id,
        provider_type=world.adapters[label].name,
        generation=seeded.generation,
        permitted_operations=frozenset({CredentialOperation.SEARCH, CredentialOperation.FETCH}),
        secret=SecretStr(seeded.secret),
        auth_mode=auth_mode,
        token_generation=1 if auth_mode == "oauth" else None,
    )


def _install_factory(
    monkeypatch: pytest.MonkeyPatch, provider: str, factory: Callable[..., ProviderAdapter]
) -> None:
    import polyweb.services.execution as execution_module

    monkeypatch.setattr(
        execution_module, "adapter_factory", lambda name: factory if name == provider else None
    )


def _restarted(world: ExecutionWorld, client: Any = None) -> ExecutionService:
    """A new execution service over the same database: a process restart."""

    return ExecutionService(
        repository=world.repository,
        secret_store=world.store,
        client=client if client is not None else object(),
        limits=world.limits,
    )


async def _record_usage(
    world: ExecutionWorld,
    *,
    provider: str,
    units: str,
    unit_kind: UnitKind,
    label: str | None = None,
    metadata: dict[str, Any] | None = None,
    count: int = 1,
) -> None:
    """Record ``count`` successful usage rows for one key, the pool, or no key."""

    credential_id = world.credentials[label].credential_id if label is not None else None
    pool_id = world.pool.id if world.pool is not None and label is not None else None
    for _ in range(count):
        await world.repository.record_usage(
            UsageEvent(
                provider=provider,
                operation=UsageOperation.SEARCH,
                units=Decimal(units),
                unit_kind=unit_kind,
                observed_at=datetime.now(UTC),
                metadata=metadata or {},
            ),
            attribution=world.project,
            credential_id=credential_id,
            pool_id=pool_id,
        )


def _sync_request(provider: str) -> UsageSyncRequest:
    return UsageSyncRequest(
        provider=provider,
        auth_mode=AuthMode.KEYED,
        observed_at=datetime.now(UTC),
        credential_generation=1,
    )


async def _brave_remaining_requests(
    service: ExecutionService, credential: Any, config: ProviderConfig
) -> Decimal | None:
    from polyweb.adapters.brave import COST_USD_PER_REQUEST

    lease = await service._lease_adapter(credential, config)
    try:
        snapshot = await lease.adapter.usage_snapshot(_sync_request("brave"))
    finally:
        lease.release()
    assert snapshot is not None and snapshot.remaining is not None
    return snapshot.remaining / COST_USD_PER_REQUEST


@pytest.fixture
async def brave_world(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[ExecutionWorld]:
    from polyweb.adapters.brave import BraveAdapter

    world = await build_execution_world(
        tmp_path, monkeypatch, provider="brave", labels=("a1", "a2")
    )
    http = httpx.AsyncClient()

    def factory(client: Any, api_key: SecretStr | None = None) -> ProviderAdapter:
        del client
        return BraveAdapter(http, api_key=api_key)

    _install_factory(monkeypatch, "brave", factory)
    try:
        yield world
    finally:
        await world.aclose()
        await http.aclose()


async def test_brave_usage_survives_restart_and_settings_change(
    brave_world: ExecutionWorld,
) -> None:
    """AC #8: counted Brave usage still counts after a restart or a settings change."""

    world = brave_world
    await _record_usage(
        world, provider="brave", units="1", unit_kind=UnitKind.REQUEST, label="a1", count=3
    )
    config = await effective_config_for_name(world.repository, "brave", strict=True)
    credential = _resolved(world, "a1")

    assert await _brave_remaining_requests(world.service, credential, config) == Decimal("997")
    restarted = _restarted(world)
    try:
        assert await _brave_remaining_requests(restarted, credential, config) == Decimal("997")
        changed = config.model_copy(update={"reset_schedule": "monthly-changed"})
        assert await _brave_remaining_requests(restarted, credential, changed) == Decimal("997")
    finally:
        await restarted.aclose()


async def test_brave_rebuild_starts_from_the_newest_vendor_header_fact(
    brave_world: ExecutionWorld,
) -> None:
    """Review finding 2 / AC #1: a rebuilt Brave adapter keeps the vendor's remaining.

    The newest scoped fact says 500 of 1000 requests remain. A rebuilt adapter
    must start from that fact minus the usage recorded after it, and it must
    not label its own counter as a vendor header report.
    """

    world = brave_world
    credential = _resolved(world, "a1")
    await world.repository.record_quota(
        QuotaSnapshot(
            provider="brave",
            source=QuotaSource.OBSERVED,
            remaining=Decimal("500"),
            limit=Decimal("1000"),
            observed_at=datetime.now(UTC),
            unit_kind=UnitKind.REQUEST,
            display_unit="requests",
            metadata={"window": "monthly"},
        ),
        credential_id=credential.credential_id,
    )
    await _record_usage(world, provider="brave", units="1", unit_kind=UnitKind.REQUEST, label="a1")
    config = await effective_config_for_name(world.repository, "brave", strict=True)

    lease = await world.service._lease_adapter(credential, config)
    try:
        snapshot = await lease.adapter.usage_snapshot(_sync_request("brave"))
    finally:
        lease.release()

    from polyweb.adapters.brave import COST_USD_PER_REQUEST

    assert snapshot is not None and snapshot.remaining is not None
    assert snapshot.remaining / COST_USD_PER_REQUEST == Decimal("499")
    assert snapshot.source == "local_ledger"


async def test_scoped_hydration_reads_start_at_the_month(brave_world: ExecutionWorld) -> None:
    """Review finding 4: a hydration read without ``since`` reads only this month."""

    from datetime import timedelta

    from polyweb.infrastructure.dates import month_start
    from polyweb.models.provider_limits import ProviderObservationScope
    from polyweb.services.provider_runtime import _ScopedQuotaReads

    world = brave_world
    credential_id = world.credentials["a1"].credential_id
    for observed_at in (month_start(datetime.now(UTC)) - timedelta(days=1), datetime.now(UTC)):
        await world.repository.record_usage(
            UsageEvent(
                provider="brave",
                operation=UsageOperation.SEARCH,
                units=Decimal("1"),
                unit_kind=UnitKind.REQUEST,
                observed_at=observed_at,
            ),
            attribution=world.project,
            credential_id=credential_id,
        )
    reads = _ScopedQuotaReads(
        world.repository,
        ProviderObservationScope(credential_id=credential_id, credential_generation=1),
    )

    events = await reads.list_provider_usage(provider="brave")

    assert [event.observed_at >= month_start(datetime.now(UTC)) for event in events] == [True]


async def test_brave_keys_count_only_their_own_usage(brave_world: ExecutionWorld) -> None:
    """AC #9: two keys of one provider never share counts; legacy rows still count."""

    world = brave_world
    await _record_usage(
        world, provider="brave", units="1", unit_kind=UnitKind.REQUEST, label="a1", count=3
    )
    await _record_usage(world, provider="brave", units="1", unit_kind=UnitKind.REQUEST, label="a2")
    await _record_usage(world, provider="brave", units="1", unit_kind=UnitKind.REQUEST)
    config = await effective_config_for_name(world.repository, "brave", strict=True)

    first = await _brave_remaining_requests(world.service, _resolved(world, "a1"), config)
    second = await _brave_remaining_requests(world.service, _resolved(world, "a2"), config)

    assert (first, second) == (Decimal("996"), Decimal("998"))
    stored = await world.repository.latest_quota(
        "brave", credential_id=world.credentials["a1"].credential_id
    )
    assert stored is not None and stored.remaining == Decimal("996")


async def test_pooled_brave_keys_share_one_balance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC #9: keys in one shared pool hydrate from the pool's one balance."""

    from polyweb.adapters.brave import BraveAdapter

    world = await build_execution_world(
        tmp_path,
        monkeypatch,
        provider="brave",
        labels=("a1", "a2"),
        pool=PoolSpec(constraints=[]),
    )
    http = httpx.AsyncClient()
    _install_factory(
        monkeypatch,
        "brave",
        lambda client, api_key=None: BraveAdapter(http, api_key=api_key),
    )
    try:
        await _record_usage(
            world, provider="brave", units="1", unit_kind=UnitKind.REQUEST, label="a1", count=2
        )
        await _record_usage(
            world, provider="brave", units="1", unit_kind=UnitKind.REQUEST, label="a2"
        )
        config = await effective_config_for_name(world.repository, "brave", strict=True)

        first = await _brave_remaining_requests(world.service, _resolved(world, "a1"), config)
        second = await _brave_remaining_requests(world.service, _resolved(world, "a2"), config)

        assert (first, second) == (Decimal("997"), Decimal("997"))
    finally:
        await world.aclose()
        await http.aclose()


@pytest.fixture
async def keenable_world(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[ExecutionWorld]:
    from polyweb.adapters.keenable import KeenableAdapter

    world = await build_execution_world(tmp_path, monkeypatch, provider="keenable")
    http = httpx.AsyncClient()

    def factory(client: Any, api_key: SecretStr | None = None) -> ProviderAdapter:
        del client
        return KeenableAdapter(http, api_key=api_key)

    _install_factory(monkeypatch, "keenable", factory)
    try:
        yield world
    finally:
        await world.aclose()
        await http.aclose()


async def _keenable_snapshot(
    service: ExecutionService, credential: Any, config: ProviderConfig
) -> Any:
    lease = await service._lease_adapter(credential, config)
    try:
        return await lease.adapter.usage_snapshot(_sync_request("keenable"))
    finally:
        lease.release()


async def test_keyed_keenable_usage_survives_restart_and_settings_change(
    keenable_world: ExecutionWorld,
) -> None:
    """AC #8: counted keyed Keenable credits still count after a restart or a settings change."""

    world = keenable_world
    await _record_usage(
        world,
        provider="keenable",
        units="4",
        unit_kind=UnitKind.CREDIT,
        label="a1",
        metadata={"mode": "keyed"},
    )
    config = await effective_config_for_name(world.repository, "keenable", strict=True)
    credential = _resolved(world, "a1")

    first = await _keenable_snapshot(world.service, credential, config)
    restarted = _restarted(world)
    try:
        after_restart = await _keenable_snapshot(restarted, credential, config)
        changed = config.model_copy(update={"reset_schedule": "monthly-changed"})
        after_change = await _keenable_snapshot(restarted, credential, changed)
    finally:
        await restarted.aclose()

    assert [item.remaining for item in (first, after_restart, after_change)] == [
        Decimal("99996")
    ] * 3


async def test_keyed_keenable_402_survives_rebuild(keenable_world: ExecutionWorld) -> None:
    """AC #1: a vendor 402 on one adapter still blocks the key after a restart rebuilds it."""

    world = keenable_world
    credential = _resolved(world, "a1")
    config = await effective_config_for_name(world.repository, "keenable", strict=True)
    lease = await world.service._lease_adapter(credential, config)
    try:
        zero = await lease.adapter.quota_after_error(402)
    finally:
        lease.release()
    assert zero is not None
    await world.repository.record_quota(zero, credential_id=credential.credential_id)

    restarted = _restarted(world)
    try:
        snapshot = await _keenable_snapshot(restarted, credential, config)
    finally:
        await restarted.aclose()

    assert snapshot is not None and snapshot.remaining == Decimal("0")


async def test_brave_estimate_after_rebuild_cannot_raise_a_vendor_fact(
    brave_world: ExecutionWorld,
) -> None:
    """AC #2 through the real build and scoped sync path, not a synthetic pool only."""

    from polyweb.models.provider_limits import Confidence, NativeUsageSnapshot

    world = brave_world
    credential = _resolved(world, "a1")
    assert world.limits is not None
    base = world.limits.observation_pool_id("brave", AuthMode.KEYED)
    assert base is not None
    pool_id = f"{base}#cred:{credential.credential_id}"
    from polyweb.models.provider_limits import NativePool

    await world.repository.limits.ensure_pool(
        NativePool(
            pool_id=pool_id,
            provider="brave",
            auth_mode=AuthMode.KEYED,
            native_unit=UnitKind.USD,
            credential_generation=credential.generation,
        )
    )
    await world.repository.limits.apply_snapshot(
        NativeUsageSnapshot(
            pool_id=pool_id,
            provider="brave",
            auth_mode=AuthMode.KEYED,
            native_unit=UnitKind.USD,
            observed_at=datetime.now(UTC),
            source="vendor_headers",
            confidence=Confidence.OBSERVED,
            remaining=Decimal("2.50"),
            allowance=Decimal("5.00"),
            credential_generation=credential.generation,
            credential_id=credential.credential_id,
        )
    )

    result = await world.service._sync_credential_limits(credential, datetime.now(UTC))
    pool = await world.repository.limits.get_pool(pool_id)

    assert result.status == "synced"
    assert pool is not None and pool.remaining is not None
    assert pool.remaining <= Decimal("2.50")


def _keenable_http(status: int = 200, credits_remaining: int | None = 4000) -> httpx.AsyncClient:
    """A Keenable transport answering every search with one billed result."""

    usage: dict[str, Any] = {"sku": "search.pro", "amount": 1, "credits": 1, "paid": True}
    if credits_remaining is not None:
        usage["credits_remaining"] = credits_remaining

    def answer(request: httpx.Request) -> httpx.Response:
        del request
        if status != 200:
            return httpx.Response(status, json={"code": "insufficient_credits"})
        return httpx.Response(
            200,
            json={"results": [{"title": "k", "url": "https://example.com/k"}], "usage": usage},
        )

    return httpx.AsyncClient(transport=httpx.MockTransport(answer))


async def test_keenable_auth_mode_comes_from_the_leased_credential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC #11: the Keenable rail follows the credential each lease builds."""

    from polyweb.adapters.keenable import KeenableAdapter

    world = await build_execution_world(
        tmp_path, monkeypatch, provider="keenable", labels=("public", "keyed")
    )
    http = httpx.AsyncClient()
    _install_factory(
        monkeypatch, "keenable", lambda client, api_key=None: KeenableAdapter(http, api_key=api_key)
    )
    rails = []
    try:
        assert world.limits is not None
        config = await effective_config_for_name(world.repository, "keenable", strict=True)
        for label, auth_mode in (("public", "keyless"), ("keyed", "api_key")):
            lease = await world.service._lease_adapter(
                _resolved(world, label, auth_mode=auth_mode), config
            )
            lease.release()
            rails.append((await world.limits.provider_view("keenable")).active_auth_mode)
    finally:
        await world.aclose()
        await http.aclose()

    assert rails == [AuthMode.KEYLESS, AuthMode.KEYED]


async def test_keyed_keenable_credits_remaining_becomes_the_keys_vendor_fact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC #11: a billed response's credits_remaining is stored as the key's trusted balance.

    The free allowance is spent, so the call is paid use; with credits left it
    must not block, and a later local estimate cannot raise the stored fact.
    """

    import polyweb.services.execution as execution_module
    from polyweb.adapters.keenable import KeenableAdapter
    from tests.fixtures.a2_execution import search_request

    world = await build_execution_world(tmp_path, monkeypatch, provider="keenable")
    http = _keenable_http(credits_remaining=4000)
    monkeypatch.setattr(execution_module, "schedule_quota_refresh", lambda *args, **kwargs: None)
    _install_factory(
        monkeypatch, "keenable", lambda client, api_key=None: KeenableAdapter(http, api_key=api_key)
    )
    try:
        await _record_usage(
            world,
            provider="keenable",
            units="100000",
            unit_kind=UnitKind.CREDIT,
            label="a1",
            metadata={"mode": "keyed"},
        )
        response = await world.service.search(
            search_request(world), attribution=world.project, context=world.context
        )
        credential = _resolved(world, "a1")
        sync_result = await world.service._sync_credential_limits(credential, datetime.now(UTC))
        assert sync_result.status == "synced"
        assert world.limits is not None
        base = world.limits.observation_pool_id("keenable", AuthMode.KEYED)
        pool = await world.repository.limits.get_pool(f"{base}#cred:{credential.credential_id}")
    finally:
        await world.aclose()
        await http.aclose()

    assert response.provider == "keenable"
    assert pool is not None
    assert (pool.source, pool.remaining) == ("vendor_api", Decimal("4000"))


async def test_keyed_keenable_402_writes_a_terminal_denial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC #11: a keyed 402 insufficient_credits stores a vendor 402 for the key."""

    from polyweb.adapters.keenable import KeenableAdapter
    from polyweb.infrastructure.resilience import ResilientRunner
    from tests.fixtures.a2_execution import search_request

    world = await build_execution_world(tmp_path, monkeypatch, provider="keenable")
    http = _keenable_http(status=402)
    _install_factory(
        monkeypatch,
        "keenable",
        lambda client, api_key=None: KeenableAdapter(
            http, api_key=api_key, runner=ResilientRunner(http, max_attempts=1)
        ),
    )
    try:
        with pytest.raises(ProviderOperationError, match="quota_exhausted"):
            await world.service.search(
                search_request(world), attribution=world.project, context=world.context
            )
        assert world.limits is not None
        base = world.limits.observation_pool_id("keenable", AuthMode.KEYED)
        credential_id = world.credentials["a1"].credential_id
        pool = await world.repository.limits.get_pool(f"{base}#cred:{credential_id}")
    finally:
        await world.aclose()
        await http.aclose()

    assert pool is not None
    assert (pool.source, pool.remaining) == ("vendor_402", Decimal("0"))


async def test_keyless_keenable_stays_unmetered_after_build(
    keenable_world: ExecutionWorld,
) -> None:
    """AC #10: a keyless Keenable adapter keeps no funds balance after hydration."""

    world = keenable_world
    await _record_usage(
        world,
        provider="keenable",
        units="1",
        unit_kind=UnitKind.REQUEST,
        label="a1",
        metadata={"mode": "keyless"},
    )
    config = await effective_config_for_name(world.repository, "keenable", strict=True)
    credential = _resolved(world, "a1", auth_mode="keyless")

    lease = await world.service._lease_adapter(credential, config)
    try:
        assert lease.adapter.limit_auth_mode is AuthMode.KEYLESS
        assert await lease.adapter.usage_snapshot(_sync_request("keenable")) is None
        assert await lease.adapter.quota() is None
    finally:
        lease.release()


class _FakeExaSdk:
    """The Exa SDK seam: counts searches and returns one priced result."""

    def __init__(self) -> None:
        self.searches = 0
        self.client = self
        self.fail_status: int | None = None

    async def aclose(self) -> None:
        return None

    async def search(self, **kwargs: object) -> object:
        from exa_py.api import CostDollars, Result
        from exa_py.api import SearchResponse as ExaSDKResponse

        del kwargs
        self.searches += 1
        if self.fail_status is not None:
            raise ValueError(f"Request failed with status code {self.fail_status}")
        return ExaSDKResponse(
            results=[Result(id="1", url="https://example.com/1", title="Exa 1")],
            resolved_search_type=None,
            auto_date=None,
            cost_dollars=CostDollars(total=0.007),
        )


async def test_exa_budget_denies_the_next_call_after_compose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC #6: the saved Exa budget applies and recorded spend at the limit denies the call."""

    from polyweb.adapters.exa import ExaAdapter
    from polyweb.configuration.provider_config import ProviderConfigUpdate
    from polyweb.infrastructure.secrets import ProviderName
    from polyweb.services.provider_runtime import patch_provider_config
    from tests.fixtures.a2_execution import search_request

    world = await build_execution_world(tmp_path, monkeypatch, provider="exa")
    sdk = _FakeExaSdk()
    http = httpx.AsyncClient()
    _install_factory(
        monkeypatch,
        "exa",
        lambda client, api_key=None: ExaAdapter(http, api_key=api_key, sdk_client=sdk),
    )
    try:
        await patch_provider_config(
            world.repository,
            ProviderName.EXA,
            ProviderConfigUpdate(exa_monthly_budget_usd=Decimal("0.010")),
        )
        await _record_usage(
            world, provider="exa", units="10.010", unit_kind=UnitKind.USD, label="a1"
        )

        with pytest.raises(ExecutionError, match="no eligible provider"):
            await world.service.search(
                search_request(world), attribution=world.project, context=world.context
            )

        assert sdk.searches == 0, "the exhausted Exa budget must deny before the vendor call"
    finally:
        await world.aclose()
        await http.aclose()


async def test_exa_429_does_not_latch_the_key_across_a_rebuild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review finding 1: an Exa 429 is a rate limit, not exhausted funds.

    The 429 must not store a zero for the key, and a rebuilt adapter must not
    restore a soft-zero block from it, so the next call reaches the vendor.
    """

    from polyweb.adapters.exa import ExaAdapter
    from polyweb.configuration.provider_config import ProviderConfigUpdate
    from polyweb.infrastructure.resilience import ResilientRunner
    from polyweb.infrastructure.secrets import ProviderName
    from polyweb.services.provider_runtime import patch_provider_config
    from tests.fixtures.a2_execution import search_request

    world = await build_execution_world(tmp_path, monkeypatch, provider="exa")
    sdk = _FakeExaSdk()
    http = httpx.AsyncClient()
    _install_factory(
        monkeypatch,
        "exa",
        lambda client, api_key=None: ExaAdapter(
            http,
            api_key=api_key,
            sdk_client=sdk,
            runner=ResilientRunner(http, max_attempts=1),
        ),
    )
    restarted: ExecutionService | None = None
    try:
        await patch_provider_config(
            world.repository,
            ProviderName.EXA,
            ProviderConfigUpdate(exa_monthly_budget_usd=Decimal("10")),
        )
        sdk.fail_status = 429
        with pytest.raises(ProviderOperationError, match="rate_limited"):
            await world.service.search(
                search_request(world), attribution=world.project, context=world.context
            )
        credential_id = world.credentials["a1"].credential_id
        stored = await world.repository.latest_quota("exa", credential_id=credential_id)
        assert stored is None or stored.remaining != Decimal("0")

        sdk.fail_status = None
        before = sdk.searches
        restarted = _restarted(world)
        response = await restarted.search(
            search_request(world), attribution=world.project, context=world.context
        )

        assert response.provider == "exa"
        assert sdk.searches == before + 1
    finally:
        if restarted is not None:
            await restarted.aclose()
        await world.aclose()
        await http.aclose()


async def test_exa_manual_credits_apply_at_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC #6: saved manual credits outrank the budget on a newly built Exa adapter."""

    from polyweb.adapters.exa import ExaAdapter

    world = await build_execution_world(tmp_path, monkeypatch, provider="exa")
    http = httpx.AsyncClient()
    _install_factory(
        monkeypatch,
        "exa",
        lambda client, api_key=None: ExaAdapter(http, api_key=api_key, sdk_client=_FakeExaSdk()),
    )
    try:
        await _record_usage(world, provider="exa", units="0.25", unit_kind=UnitKind.USD, label="a1")
        config = (await effective_config_for_name(world.repository, "exa", strict=True)).model_copy(
            update={
                "exa_monthly_budget_usd": Decimal("10"),
                "exa_manual_starting_credits_usd": Decimal("2"),
            }
        )
        lease = await world.service._lease_adapter(_resolved(world, "a1"), config)
        try:
            snapshot = await lease.adapter.quota()
        finally:
            lease.release()

        assert snapshot is not None
        assert (snapshot.limit, snapshot.remaining) == (Decimal("2"), Decimal("1.75"))
    finally:
        await world.aclose()
        await http.aclose()


@pytest.fixture
async def parallel_world(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[ExecutionWorld]:
    from polyweb.adapters.parallel import ParallelAdapter

    world = await build_execution_world(tmp_path, monkeypatch, provider="parallel")
    http = httpx.AsyncClient()
    _install_factory(
        monkeypatch,
        "parallel",
        lambda client, api_key=None: ParallelAdapter(http, api_key=api_key),
    )
    try:
        yield world
    finally:
        await world.aclose()
        await http.aclose()


async def test_parallel_free_seed_applies_to_api_key_credentials(
    parallel_world: ExecutionWorld,
) -> None:
    """AC #7: the saved Parallel free seed and the key's spend apply at build."""

    world = parallel_world
    await _record_usage(world, provider="parallel", units="0.5", unit_kind=UnitKind.USD, label="a1")
    config = (
        await effective_config_for_name(world.repository, "parallel", strict=True)
    ).model_copy(update={"parallel_free_seed_usd": Decimal("5")})

    lease = await world.service._lease_adapter(_resolved(world, "a1"), config)
    try:
        snapshot = await lease.adapter.quota()
    finally:
        lease.release()

    assert snapshot is not None
    assert (snapshot.limit, snapshot.remaining) == (Decimal("5"), Decimal("4.5"))


async def test_parallel_free_seed_skips_oauth_credentials(
    parallel_world: ExecutionWorld,
) -> None:
    """AC #7: an OAuth Parallel credential never receives the API-key free seed."""

    world = parallel_world
    config = (
        await effective_config_for_name(world.repository, "parallel", strict=True)
    ).model_copy(update={"parallel_free_seed_usd": Decimal("5")})
    async with httpx.AsyncClient() as http:
        service = _restarted(world, client=http)
        try:
            lease = await service._lease_adapter(_resolved(world, "a1", auth_mode="oauth"), config)
            try:
                assert await lease.adapter.quota() is None
            finally:
                lease.release()
            seeded = await service._lease_adapter(_resolved(world, "a1"), config)
            try:
                assert await seeded.adapter.quota() is not None
            finally:
                seeded.release()
        finally:
            await service.aclose()


async def test_cached_adapter_is_prepared_once(
    parallel_world: ExecutionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cached adapter keeps its state: preparation runs once per built adapter."""

    from polyweb.adapters.parallel import ParallelAdapter

    world = parallel_world
    config = (
        await effective_config_for_name(world.repository, "parallel", strict=True)
    ).model_copy(update={"parallel_free_seed_usd": Decimal("5")})
    calls = 0
    original = ParallelAdapter.hydrate_quota

    async def counting(self: ParallelAdapter, repository: Any) -> Any:
        nonlocal calls
        calls += 1
        return await original(self, repository)

    monkeypatch.setattr(ParallelAdapter, "hydrate_quota", counting)
    credential = _resolved(world, "a1")
    for _ in range(3):
        lease = await world.service._lease_adapter(credential, config)
        lease.release()

    assert calls == 1


async def test_failed_preparation_is_retried_on_the_next_lease(
    parallel_world: ExecutionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review finding 3: a failed restore does not leave the adapter unhydrated."""

    from polyweb.adapters.parallel import ParallelAdapter

    world = parallel_world
    await _record_usage(world, provider="parallel", units="0.5", unit_kind=UnitKind.USD, label="a1")
    config = (
        await effective_config_for_name(world.repository, "parallel", strict=True)
    ).model_copy(update={"parallel_free_seed_usd": Decimal("5")})
    calls = 0
    original = ParallelAdapter.hydrate_quota

    async def failing_once(self: ParallelAdapter, repository: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("database read failed")
        return await original(self, repository)

    monkeypatch.setattr(ParallelAdapter, "hydrate_quota", failing_once)
    credential = _resolved(world, "a1")
    first = await world.service._lease_adapter(credential, config)
    first.release()
    second = await world.service._lease_adapter(credential, config)
    try:
        snapshot = await second.adapter.quota()
    finally:
        second.release()

    assert calls == 2
    assert snapshot is not None and snapshot.remaining == Decimal("4.5")


async def test_retired_preparation_does_not_record_its_stale_hydration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review finding F3: a manual record retires an entry whose preparation still runs.

    The preparation read the 402 before the record was written. Its snapshot
    must not become the key's newest routing observation, or the next rebuild
    restores Exa's soft-zero block from it again.
    """

    from polyweb.adapters.exa import ExaAdapter

    world = await build_execution_world(tmp_path, monkeypatch, provider="exa")
    http = httpx.AsyncClient()
    _install_factory(
        monkeypatch,
        "exa",
        lambda client, api_key=None: ExaAdapter(http, api_key=api_key, sdk_client=_FakeExaSdk()),
    )
    restarted: ExecutionService | None = None
    try:
        credential = _resolved(world, "a1")
        config = (await effective_config_for_name(world.repository, "exa", strict=True)).model_copy(
            update={"exa_monthly_budget_usd": Decimal("10")}
        )
        lease = await world.service._lease_adapter(credential, config)
        try:
            zero = lease.adapter.quota_after_error(402)
        finally:
            lease.release()
        assert zero is not None
        await world.repository.record_quota(zero, credential_id=credential.credential_id)

        read_done = asyncio.Event()
        gate = asyncio.Event()
        original = ExaAdapter.hydrate_quota

        async def held(self: ExaAdapter, repository: Any) -> Any:
            snapshot = await original(self, repository)
            read_done.set()
            await gate.wait()
            return snapshot

        monkeypatch.setattr(ExaAdapter, "hydrate_quota", held)
        # The Set balance request stamps its record when it starts, before the
        # preparation reads the store, and writes it after that read.
        recorded_at = datetime.now(UTC)
        restarted = _restarted(world)
        waiting = asyncio.create_task(restarted._lease_adapter(credential, config))
        await asyncio.wait_for(read_done.wait(), timeout=5)

        await world.repository.record_quota(
            QuotaSnapshot(
                provider="exa",
                source=QuotaSource.ESTIMATED,
                remaining=Decimal("10"),
                limit=Decimal("10"),
                unit_kind=UnitKind.USD,
                observed_at=recorded_at,
                metadata={"manual_anchor": True, "window": "monthly"},
            ),
            credential_id=credential.credential_id,
        )
        restarted.retire_credential_adapters({credential.credential_id})
        gate.set()
        (await asyncio.wait_for(waiting, timeout=5)).release()

        latest = await world.repository.latest_quota("exa", credential_id=credential.credential_id)
    finally:
        if restarted is not None:
            await restarted.aclose()
        await world.aclose()
        await http.aclose()

    assert latest is not None
    assert (latest.remaining, latest.metadata.get("manual_anchor")) == (Decimal("10"), True)


async def test_keyed_keenable_credits_remaining_survives_a_native_sync_and_rebuild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review finding F5: the vendor's credits_remaining outlives the scoped sync projection.

    The scoped sync writes the newest routing snapshot of the key. A rebuilt
    adapter must still restore the reported balance from it, not fall back
    to the free-allowance estimate.
    """

    import polyweb.services.execution as execution_module
    from polyweb.adapters.keenable import KeenableAdapter
    from tests.fixtures.a2_execution import search_request

    world = await build_execution_world(tmp_path, monkeypatch, provider="keenable")
    http = _keenable_http(credits_remaining=4000)
    monkeypatch.setattr(execution_module, "schedule_quota_refresh", lambda *args, **kwargs: None)
    _install_factory(
        monkeypatch, "keenable", lambda client, api_key=None: KeenableAdapter(http, api_key=api_key)
    )
    restarted: ExecutionService | None = None
    try:
        await _record_usage(
            world,
            provider="keenable",
            units="100000",
            unit_kind=UnitKind.CREDIT,
            label="a1",
            metadata={"mode": "keyed"},
        )
        await world.service.search(
            search_request(world), attribution=world.project, context=world.context
        )
        credential = _resolved(world, "a1")
        sync_result = await world.service._sync_credential_limits(credential, datetime.now(UTC))
        assert sync_result.status == "synced"
        latest = await world.repository.latest_quota(
            "keenable", credential_id=credential.credential_id
        )
        assert latest is not None and latest.metadata.get("native_sync") is True

        config = await effective_config_for_name(world.repository, "keenable", strict=True)
        restarted = _restarted(world)
        snapshot = await _keenable_snapshot(restarted, credential, config)
    finally:
        if restarted is not None:
            await restarted.aclose()
        await world.aclose()
        await http.aclose()

    assert snapshot is not None
    assert (snapshot.source, snapshot.remaining) == ("vendor_api", Decimal("4000"))


async def test_manual_record_during_the_hydration_write_stays_the_newest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B3: the retired-adapter check is part of the hydration write itself.

    The preparation read the 402 and passed every check before its write. A
    Set balance request then records the key's balance and retires the
    adapter before the hydration's insert runs. The stale hydration must not
    become the key's newest routing observation.
    """

    from polyweb.adapters.exa import ExaAdapter

    world = await build_execution_world(tmp_path, monkeypatch, provider="exa")
    http = httpx.AsyncClient()
    _install_factory(
        monkeypatch,
        "exa",
        lambda client, api_key=None: ExaAdapter(http, api_key=api_key, sdk_client=_FakeExaSdk()),
    )
    restarted: ExecutionService | None = None
    try:
        credential = _resolved(world, "a1")
        config = (await effective_config_for_name(world.repository, "exa", strict=True)).model_copy(
            update={"exa_monthly_budget_usd": Decimal("10")}
        )
        lease = await world.service._lease_adapter(credential, config)
        try:
            zero = lease.adapter.quota_after_error(402)
        finally:
            lease.release()
        assert zero is not None
        await world.repository.record_quota(zero, credential_id=credential.credential_id)

        record = QuotaSnapshot(
            provider="exa",
            source=QuotaSource.ESTIMATED,
            remaining=Decimal("10"),
            limit=Decimal("10"),
            unit_kind=UnitKind.USD,
            observed_at=datetime.now(UTC),
            metadata={"manual_anchor": True, "window": "monthly"},
        )
        restarted = _restarted(world)
        service = restarted
        original = world.repository.record_quota
        landed = False

        async def racing(snapshot: QuotaSnapshot, **kwargs: Any) -> Any:
            nonlocal landed
            if not landed and snapshot.metadata.get("manual_anchor") is not True:
                landed = True
                await original(record, credential_id=credential.credential_id)
                service.retire_credential_adapters({credential.credential_id})
            return await original(snapshot, **kwargs)

        monkeypatch.setattr(world.repository, "record_quota", racing)
        (await restarted._lease_adapter(credential, config)).release()
        latest = await world.repository.latest_quota("exa", credential_id=credential.credential_id)
    finally:
        if restarted is not None:
            await restarted.aclose()
        await world.aclose()
        await http.aclose()

    assert landed, "the preparation never wrote its hydration"
    assert latest is not None
    assert (latest.remaining, latest.metadata.get("manual_anchor")) == (Decimal("10"), True)


async def test_pooled_key_counts_its_usage_from_before_it_joined_the_pool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A7: a pool's balance includes what its keys spent before they were pooled."""

    from polyweb.adapters.brave import BraveAdapter

    world = await build_execution_world(
        tmp_path,
        monkeypatch,
        provider="brave",
        labels=("a1", "a2"),
        pool=PoolSpec(constraints=[]),
    )
    http = httpx.AsyncClient()
    _install_factory(
        monkeypatch,
        "brave",
        lambda client, api_key=None: BraveAdapter(http, api_key=api_key),
    )
    try:
        for _ in range(2):
            await world.repository.record_usage(
                UsageEvent(
                    provider="brave",
                    operation=UsageOperation.SEARCH,
                    units=Decimal("1"),
                    unit_kind=UnitKind.REQUEST,
                    observed_at=datetime.now(UTC),
                ),
                attribution=world.project,
                credential_id=world.credentials["a1"].credential_id,
            )
        await _record_usage(
            world, provider="brave", units="1", unit_kind=UnitKind.REQUEST, label="a2"
        )
        config = await effective_config_for_name(world.repository, "brave", strict=True)

        first = await _brave_remaining_requests(world.service, _resolved(world, "a1"), config)
        second = await _brave_remaining_requests(world.service, _resolved(world, "a2"), config)
    finally:
        await world.aclose()
        await http.aclose()

    assert (first, second) == (Decimal("997"), Decimal("997"))


async def _rebuilt_exa_spend_and_remaining(
    world: ExecutionWorld, label: str, config: ProviderConfig
) -> tuple[Decimal, Decimal | None]:
    restarted = _restarted(world)
    try:
        lease = await restarted._lease_adapter(_resolved(world, label), config)
        try:
            snapshot = await lease.adapter.quota()
        finally:
            lease.release()
    finally:
        await restarted.aclose()
    assert snapshot is not None
    spend = snapshot.metadata["spend_usd"]
    assert isinstance(spend, Decimal)
    return spend, snapshot.remaining


async def test_exa_pool_usage_attribution_across_leave_rejoin_and_transfer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """POLYWEBMCP-36: current-membership attribution across join, leave, rejoin, and transfer."""

    from datetime import timedelta

    from polyweb.adapters.exa import ExaAdapter
    from polyweb.infrastructure.dates import month_start
    from polyweb.models.credentials import CredentialOperation
    from polyweb.models.projects import DEFAULT_INSTALLATION_ACCOUNT_ID
    from polyweb.models.schema_enums import UpstreamScope
    from polyweb.persistence.pools import UpstreamPoolRepository

    world = await build_execution_world(
        tmp_path, monkeypatch, provider="exa", labels=("a1", "a2", "unrelated")
    )
    http = httpx.AsyncClient()
    _install_factory(
        monkeypatch,
        "exa",
        lambda client, api_key=None: ExaAdapter(http, api_key=api_key, sdk_client=_FakeExaSdk()),
    )
    a1_id = world.credentials["a1"].credential_id
    a2_id = world.credentials["a2"].credential_id
    unrelated_id = world.credentials["unrelated"].credential_id
    base = month_start(datetime.now(UTC))
    both_ops = (CredentialOperation.SEARCH, CredentialOperation.FETCH)

    async def set_links(cid: Any, pool_id: Any, *, unlink: bool = False) -> None:
        async with world.repository.session() as session:
            pools = UpstreamPoolRepository(session)
            for op in both_ops:
                if unlink:
                    assert await pools.unlink_credential(
                        credential_id=cid, operation=op, pool_id=pool_id
                    )
                else:
                    await pools.link_credential(
                        credential_id=cid, operation=op, pool_id=pool_id, provider_type="exa"
                    )
            await session.commit()

    async def ledger_sum(*, pool_id: Any = None, credential_id: Any = None) -> tuple[Decimal, int]:
        rows = await world.repository.list_provider_usage(
            provider="exa", since=base, pool_id=pool_id, credential_id=credential_id
        )
        return sum((row.units for row in rows), Decimal("0")), len(rows)

    try:
        async with world.repository.session() as session:
            pools = UpstreamPoolRepository(session)
            pool_1, pool_2 = [
                await pools.create_pool(
                    account_id=DEFAULT_INSTALLATION_ACCOUNT_ID,
                    provider_type="exa",
                    upstream_scope=UpstreamScope.ACCOUNT,
                    pool_key=key,
                    label=key,
                    constraints=[],
                )
                for key in ("exa-pool-1", "exa-pool-2")
            ]
            await session.commit()

        # Prior-month unpooled spend (excluded) + current-month pre-join unpooled + unrelated key.
        for cid, units, observed_at, pid in (
            (a1_id, "3.00", base - timedelta(seconds=1), None),
            (a1_id, "2.00", base + timedelta(seconds=1), None),
            (a1_id, "1.00", base + timedelta(seconds=2), pool_1.id),
            (a2_id, "1.00", base + timedelta(seconds=3), pool_1.id),
            (unrelated_id, "0.50", base + timedelta(seconds=4), None),
        ):
            await world.repository.record_usage(
                UsageEvent(
                    provider="exa",
                    operation=UsageOperation.SEARCH,
                    units=Decimal(units),
                    unit_kind=UnitKind.USD,
                    observed_at=observed_at,
                ),
                attribution=world.project,
                credential_id=cid,
                pool_id=pid,
            )

        config = (await effective_config_for_name(world.repository, "exa", strict=True)).model_copy(
            update={"exa_monthly_budget_usd": Decimal("10")}
        )
        rebuilt = _rebuilt_exa_spend_and_remaining

        # Phase 1 — Join: a1 and a2 link to pool_1 for both operations; pre-join $2 counts once.
        await set_links(a1_id, pool_1.id)
        await set_links(a2_id, pool_1.id)
        assert await ledger_sum(pool_id=pool_1.id) == (Decimal("4.00"), 3)
        assert await rebuilt(world, "a2", config) == (Decimal("4.00"), Decimal("16.00"))
        assert await rebuilt(world, "unrelated", config) == (Decimal("0.50"), Decimal("19.50"))

        # Phase 2 — Leave: a1 unlinks; pool-tagged $2 stays in pool_1, pre-join $2 returns to a1.
        await set_links(a1_id, pool_1.id, unlink=True)
        assert await ledger_sum(pool_id=pool_1.id) == (Decimal("2.00"), 2)
        assert await ledger_sum(credential_id=a1_id) == (Decimal("2.00"), 1)
        assert await rebuilt(world, "a2", config) == (Decimal("2.00"), Decimal("18.00"))
        assert await rebuilt(world, "a1", config) == (Decimal("2.00"), Decimal("18.00"))

        # Phase 3 — Rejoin: a1 relinks to pool_1; pre-join $2 counts once in pool_1 again.
        await set_links(a1_id, pool_1.id)
        assert await ledger_sum(pool_id=pool_1.id) == (Decimal("4.00"), 3)
        assert await rebuilt(world, "a2", config) == (Decimal("4.00"), Decimal("16.00"))

        # Phase 4 — Transfer: a1 relinks directly to pool_2; pre-join $2 moves, pool_1 rows stay.
        await set_links(a1_id, pool_2.id)
        assert await ledger_sum(pool_id=pool_1.id) == (Decimal("2.00"), 2)
        assert await ledger_sum(pool_id=pool_2.id) == (Decimal("2.00"), 1)
        assert await rebuilt(world, "a2", config) == (Decimal("2.00"), Decimal("18.00"))
        assert await rebuilt(world, "a1", config) == (Decimal("2.00"), Decimal("18.00"))
        assert await rebuilt(world, "unrelated", config) == (Decimal("0.50"), Decimal("19.50"))
    finally:
        await world.aclose()
        await http.aclose()


async def test_exa_prepare_adapter_quota_hydrates_prior_month_bonus_overflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """prepare_adapter_quota preserves all-history Exa onboarding bonus deductions in Month 2."""

    from datetime import timedelta

    from polyweb.adapters.exa import ExaAdapter
    from polyweb.infrastructure.dates import month_start
    from polyweb.services.provider_runtime import ProviderObservationScope, prepare_adapter_quota

    world = await build_execution_world(tmp_path, monkeypatch, provider="exa")
    http = httpx.AsyncClient()
    adapter = ExaAdapter(http, api_key=SecretStr("exa-test-key"), sdk_client=_FakeExaSdk())
    try:
        cred_id = world.credentials["a1"].credential_id
        prior_month = month_start(datetime.now(UTC)) - timedelta(days=5)
        await world.repository.record_usage(
            UsageEvent(
                provider="exa",
                operation=UsageOperation.SEARCH,
                units=Decimal("13.00"),
                unit_kind=UnitKind.USD,
                observed_at=prior_month,
            ),
            attribution=world.project,
            credential_id=cred_id,
        )
        config = (await effective_config_for_name(world.repository, "exa", strict=True)).model_copy(
            update={"exa_monthly_budget_usd": Decimal("10")}
        )
        await prepare_adapter_quota(
            adapter,
            world.repository,
            config,
            auth_mode="api_key",
            scope=ProviderObservationScope(
                credential_id=cred_id,
                credential_generation=world.credentials["a1"].generation,
            ),
        )
        snapshot = await adapter.quota()
        assert snapshot is not None
        assert (snapshot.limit, snapshot.remaining) == (Decimal("17"), Decimal("17"))
        assert snapshot.metadata["grant_remaining_usd"] == Decimal("10")
        assert snapshot.metadata["bonus_remaining_usd"] == Decimal("7")

        stored = await world.repository.latest_quota("exa", credential_id=cred_id)
        assert stored is not None
        assert (stored.limit, stored.remaining) == (Decimal("17"), Decimal("17"))
        assert stored.metadata["bonus_remaining_usd"] == Decimal("7")
    finally:
        await adapter.aclose()
        await world.aclose()
        await http.aclose()


async def test_parallel_prepare_adapter_quota_preserves_same_month_402_and_clears_prior_month_402(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """prepare_adapter_quota keeps same-month 402 blocking on restart and clears prior-month 402."""

    from datetime import timedelta

    from polyweb.adapters.parallel import ParallelAdapter
    from polyweb.infrastructure.dates import month_start
    from polyweb.models.provider_limits import Confidence, UsageSyncRequest
    from polyweb.services.monitoring import is_hard_quota_exhausted
    from polyweb.services.provider_runtime import ProviderObservationScope, prepare_adapter_quota

    world = await build_execution_world(
        tmp_path, monkeypatch, provider="parallel", labels=("same", "prior")
    )
    http = httpx.AsyncClient()
    adapters: list[ParallelAdapter] = []
    try:
        config = (
            await effective_config_for_name(world.repository, "parallel", strict=True)
        ).model_copy(update={"parallel_free_seed_usd": Decimal("5")})
        now = datetime.now(UTC)

        # (2a) Same-month 402 survives prepare_adapter_quota() restart without downgrading.
        same_cred = world.credentials["same"]
        initial = ParallelAdapter(http, api_key=SecretStr("pk-same"), free_seed=Decimal("5"))
        adapters.append(initial)
        observed_402 = initial.quota_after_error(402)
        assert observed_402 is not None
        await world.repository.record_quota(
            observed_402,
            credential_id=same_cred.credential_id,
            credential_generation=same_cred.generation,
        )
        restarted = ParallelAdapter(http, api_key=SecretStr("pk-same"))
        adapters.append(restarted)
        await prepare_adapter_quota(
            restarted,
            world.repository,
            config,
            auth_mode="api_key",
            scope=ProviderObservationScope(
                credential_id=same_cred.credential_id,
                credential_generation=same_cred.generation,
            ),
        )
        same_latest = await world.repository.latest_quota(
            "parallel", credential_id=same_cred.credential_id
        )
        assert same_latest is not None
        assert same_latest.source is QuotaSource.OBSERVED
        assert same_latest.remaining == Decimal("0")
        assert same_latest.metadata.get("exhaustion") is True
        assert same_latest.metadata.get("exhaustion_status") == 402
        assert is_hard_quota_exhausted("parallel", same_latest, now=now) is True
        assert restarted._soft_zero is True

        # (2b) Prior-month 402 clears on Month 2 prepare_adapter_quota() and restores $5.
        prior_cred = world.credentials["prior"]
        current_month = month_start(now)
        await world.repository.record_quota(
            QuotaSnapshot(
                provider="parallel",
                source=QuotaSource.OBSERVED,
                remaining=Decimal("0"),
                limit=Decimal("5"),
                observed_at=current_month - timedelta(days=5),
                reset_at=current_month,
                unit_kind=UnitKind.USD,
                display_unit="USD",
                metadata={
                    "soft_zero": True,
                    "window": "monthly",
                    "exhaustion": True,
                    "exhaustion_status": 402,
                },
            ),
            credential_id=prior_cred.credential_id,
            credential_generation=prior_cred.generation,
        )
        month2 = ParallelAdapter(http, api_key=SecretStr("pk-prior"))
        adapters.append(month2)
        await prepare_adapter_quota(
            month2,
            world.repository,
            config,
            auth_mode="api_key",
            scope=ProviderObservationScope(
                credential_id=prior_cred.credential_id,
                credential_generation=prior_cred.generation,
            ),
        )
        assert month2._soft_zero is False
        month2_latest = await world.repository.latest_quota(
            "parallel", credential_id=prior_cred.credential_id
        )
        assert month2_latest is not None
        assert month2_latest.source is QuotaSource.ESTIMATED
        assert (month2_latest.remaining, month2_latest.limit) == (Decimal("5"), Decimal("5"))
        assert is_hard_quota_exhausted("parallel", month2_latest, now=now) is False
        month2_sync = await month2.usage_snapshot(
            UsageSyncRequest(provider="parallel", auth_mode=AuthMode.KEYED, observed_at=now)
        )
        assert month2_sync is not None
        assert (month2_sync.source, month2_sync.confidence, month2_sync.remaining) == (
            "local_ledger",
            Confidence.ESTIMATED,
            Decimal("5"),
        )
    finally:
        for adapter in adapters:
            await adapter.aclose()
        await world.aclose()
        await http.aclose()


async def test_keyed_and_keyless_keenable_credentials_keep_separate_rails_under_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """POLYWEBMCP-32: ExecutionService keeps keyed & keyless Keenable rails independent."""

    from datetime import timedelta

    import polyweb.services.execution as execution_module
    from polyweb.adapters.keenable import KeenableAdapter
    from polyweb.models.contracts import RoutingMode, RoutingPreference
    from polyweb.models.credentials import CredentialOperation as Op
    from polyweb.models.projects import DEFAULT_INSTALLATION_ACCOUNT_ID as ACC_ID
    from polyweb.models.projects import CredentialOwnerScope as Scope
    from polyweb.models.provider_limits import LimitDeniedError, NativeUsageSnapshot
    from polyweb.persistence.bindings import ProjectBindingRepository
    from polyweb.persistence.credentials import CredentialRepository
    from polyweb.persistence.limit_rows import LimitAdmissionRow, RateAttemptRow
    from tests.fixtures.a2_execution import fetch_request, search_request

    world = await build_execution_world(
        tmp_path, monkeypatch, provider="keenable", labels=("keyed",)
    )
    monkeypatch.setattr(execution_module, "schedule_quota_refresh", lambda *args, **kwargs: None)
    pid, uid, ops = (
        world.project.project_id,
        world.project.actor_id,
        frozenset({Op.SEARCH, Op.FETCH}),
    )
    async with world.repository.session() as session:
        creds, binds = CredentialRepository(session), ProjectBindingRepository(session)
        kl_cred = await creds.insert_credential(
            account_id=ACC_ID,
            provider_type="keenable",
            owner_scope=Scope.SYSTEM,
            owner_project_id=None,
            owner_user_id=uid,
            label="public",
            auth_mode="keyless",
            created_by=uid,
        )
        await creds.upsert_grant(
            credential_id=kl_cred.id, project_id=pid, permitted_operations=ops, granted_by=uid
        )
        kl_bind = await binds.create(
            project_id=pid,
            credential_id=kl_cred.id,
            credential_scope=Scope.SYSTEM,
            route_label="public",
            created_by=uid,
            priority=1,
        )
        assert await binds.set_enabled_operations(
            project_id=pid, binding_id=kl_bind.id, operations=ops, expected_version=kl_bind.version
        )
        await session.commit()

    calls: list[tuple[str, bool]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        has_key, is_fetch = "x-api-key" in req.headers, "fetch" in req.url.path
        calls.append((req.url.path, has_key))
        body: dict[str, Any] = (
            {"content": "doc", "title": "T"}
            if is_fetch
            else {"results": [{"title": "k", "url": "https://example.com/k"}]}
        )
        if has_key:
            body["usage"] = {"credits": 2 if is_fetch else 3, "paid": False}
        return httpx.Response(200, json=body)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    _install_factory(
        monkeypatch, "keenable", lambda client, api_key=None: KeenableAdapter(http, api_key=api_key)
    )
    k_id, kl_id = world.credentials["keyed"].credential_id, kl_cred.id
    k_r = RoutingPreference(
        mode=RoutingMode.REQUIRE,
        providers=("keenable",),
        binding_id=world.credentials["keyed"].binding_id,
    )
    kl_r = RoutingPreference(
        mode=RoutingMode.REQUIRE, providers=("keenable",), binding_id=kl_bind.id
    )
    kw = {"attribution": world.project, "context": world.context}
    try:
        assert world.limits is not None
        k_pool_id = f"{world.limits.observation_pool_id('keenable', AuthMode.KEYED)}#cred:{k_id}"
        await world.repository.limits.apply_snapshot(
            NativeUsageSnapshot(
                pool_id=k_pool_id,
                provider="keenable",
                auth_mode=AuthMode.KEYED,
                native_unit=UnitKind.REQUEST,
                observed_at=datetime.now(UTC) - timedelta(seconds=10),
                remaining=Decimal("100000"),
                allowance=Decimal("100000"),
                credential_generation=world.credentials["keyed"].generation,
            )
        )

        # Fast path (pre_dispatch_sync) then slow path (admit_attempt).
        await world.service.search(search_request(world, routing=k_r), **kw)
        await world.service.search(search_request(world, query="kl-fast", routing=kl_r), **kw)
        await world.service.fetch(
            fetch_request(world, url="https://example.com/fast", routing=kl_r), **kw
        )
        saved_fast, world.repository._fast = world.repository._fast, None
        try:
            await world.service.fetch(
                fetch_request(world, url="https://example.com/k-slow", routing=k_r), **kw
            )
            await world.service.search(search_request(world, query="kl-slow", routing=kl_r), **kw)
        finally:
            world.repository._fast = saved_fast

        assert (world.limits.keenable_auth_mode(k_id), world.limits.keenable_auth_mode(kl_id)) == (
            AuthMode.KEYED,
            AuthMode.KEYLESS,
        )
        view = await world.limits.provider_view("keenable")
        assert view.active_auth_mode is AuthMode.KEYED
        assert (
            await world.limits.provider_view("keenable", credential_id=kl_id)
        ).active_auth_mode is AuthMode.KEYLESS
        k_pool = await world.repository.limits.get_pool(k_pool_id)
        assert k_pool is not None and k_pool.remaining == Decimal("99995")
        k_auth, kl_auth = view.auth(AuthMode.KEYED), view.auth(AuthMode.KEYLESS)
        assert k_auth is not None and kl_auth is not None and k_auth.rate_progress == []
        bars = {bar.bucket_id: bar for bar in kl_auth.rate_progress}
        assert (
            bars["keenable:keyless:search:requests"].remaining,
            bars["keenable:keyless:fetch:requests"].remaining,
        ) == (
            Decimal("998"),
            Decimal("999"),
        )

        async with world.repository.session() as session:
            adms = list(
                (
                    await session.scalars(
                        select(LimitAdmissionRow).where(LimitAdmissionRow.provider == "keenable")
                    )
                ).all()
            )
            rates = list(
                (
                    await session.scalars(
                        select(RateAttemptRow).where(RateAttemptRow.provider == "keenable")
                    )
                ).all()
            )
        assert [(a.auth_mode, a.pool_id) for a in adms if a.credential_id == str(k_id)] == [
            ("keyed", k_pool_id)
        ] * 2
        assert [(a.auth_mode, a.pool_id) for a in adms if a.credential_id == str(kl_id)] == [
            ("keyless", None)
        ] * 3
        assert {r.bucket_id for r in rates if r.credential_id == str(k_id)} == {
            f"keenable:keyed:requests#cred:{k_id}"
        }
        assert {r.bucket_id for r in rates if r.credential_id == str(kl_id)} == {
            f"keenable:keyless:search:requests#cred:{kl_id}",
            f"keenable:keyless:fetch:requests#cred:{kl_id}",
        }

        await world.limits.record_terminal_402("keenable", AuthMode.KEYED, credential_id=k_id)
        with pytest.raises(LimitDeniedError) as denied:
            await world.service.search(search_request(world, query="blocked", routing=k_r), **kw)
        assert denied.value.status_code == 402
        assert (
            await world.service.search(search_request(world, query="open", routing=kl_r), **kw)
        ).provider == "keenable"
        usage_rows = {
            item.key_id: item.balance
            for item in await world.service.vault_key_usage("keenable", uid)
        }
        assert usage_rows[kl_id] is None
    finally:
        await world.aclose()
        await http.aclose()

    assert calls == [
        ("/v1/search", True),
        ("/v1/search/public", False),
        ("/v1/fetch/public", False),
        ("/v1/fetch", True),
        ("/v1/search/public", False),
        ("/v1/search/public", False),
    ]


async def test_keenable_rail_lifecycle_rotation_eviction_set_limits_and_db_prune(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """POLYWEBMCP-32: rotation keeps rail; set_limits re-registers; retire/evict/DB-delete clear."""

    from dataclasses import replace

    from sqlalchemy import update

    from polyweb.adapters.keenable import KeenableAdapter
    from polyweb.persistence.credentials import ProviderCredentialRow
    from polyweb.services.provider_limits import ProviderLimitsService

    world = await build_execution_world(
        tmp_path, monkeypatch, provider="keenable", labels=("keyed", "public", "other")
    )
    http = httpx.AsyncClient()
    _install_factory(
        monkeypatch, "keenable", lambda client, api_key=None: KeenableAdapter(http, api_key=api_key)
    )
    service = ExecutionService(
        repository=world.repository,
        secret_store=world.store,
        client=http,
        limits=world.limits,
        max_cache_adapters=2,
        enable_cache=False,
    )
    k_id = world.credentials["keyed"].credential_id
    kl_id = world.credentials["public"].credential_id
    try:
        assert world.limits is not None
        config = await effective_config_for_name(world.repository, "keenable", strict=True)
        k_cred = _resolved(world, "keyed", auth_mode="api_key")
        kl_cred = _resolved(world, "public", auth_mode="keyless")
        other_cred = _resolved(world, "other", auth_mode="keyless")

        # Lease keyed + keyless -> KEYED active rail.
        (await service._lease_adapter(k_cred, config)).release()
        (await service._lease_adapter(kl_cred, config)).release()
        assert (await world.limits.provider_view("keenable")).active_auth_mode is AuthMode.KEYED

        # Generation rotation preserves keyed rail instead of wiping it when gen 1 drops.
        k_gen2 = replace(k_cred, generation=k_cred.generation + 1)
        (await service._lease_adapter(k_gen2, config)).release()
        assert world.limits.keenable_auth_mode(k_id) is AuthMode.KEYED
        assert (await world.limits.provider_view("keenable")).active_auth_mode is AuthMode.KEYED

        # Swapping limits via set_limits re-registers rail on cached adapter hits (prepared=False).
        new_limits = ProviderLimitsService(world.repository.limits)
        await new_limits.initialize()
        service.set_limits(new_limits)
        assert new_limits.keenable_auth_mode(k_id) is None
        cached_k = await service._lease_adapter(k_gen2, config)
        cached_kl = await service._lease_adapter(kl_cred, config)
        assert (cached_k.prepared, cached_kl.prepared) == (False, False)
        cached_k.release()
        cached_kl.release()
        assert (new_limits.keenable_auth_mode(k_id), new_limits.keenable_auth_mode(kl_id)) == (
            AuthMode.KEYED,
            AuthMode.KEYLESS,
        )
        assert (await new_limits.provider_view("keenable")).active_auth_mode is AuthMode.KEYED

        # Retiring the keyed credential clears its rail -> view transitions back to KEYLESS.
        service.retire_credential_adapters({k_id})
        assert new_limits.keenable_auth_mode(k_id) is None
        assert (await new_limits.provider_view("keenable")).active_auth_mode is AuthMode.KEYLESS

        # Re-lease keyed, touch keyless so keyed is LRU, then lease a 3rd cred to evict keyed.
        (await service._lease_adapter(k_gen2, config)).release()
        (await service._lease_adapter(kl_cred, config)).release()
        assert (await new_limits.provider_view("keenable")).active_auth_mode is AuthMode.KEYED
        (await service._lease_adapter(other_cred, config)).release()
        assert new_limits.keenable_auth_mode(k_id) is None
        assert (await new_limits.provider_view("keenable")).active_auth_mode is AuthMode.KEYLESS

        # Cross-process deletion: stale rail on limits is pruned by provider_view("keenable").
        new_limits.apply_keenable_auth_mode(AuthMode.KEYED, credential_id=k_id)
        assert (await new_limits.provider_view("keenable")).active_auth_mode is AuthMode.KEYED
        async with world.repository.session() as session:
            await session.execute(
                update(ProviderCredentialRow)
                .where(ProviderCredentialRow.id == str(k_id))
                .values(status="deleted")
            )
            await session.commit()
        assert (await new_limits.provider_view("keenable")).active_auth_mode is AuthMode.KEYLESS
        assert new_limits.keenable_auth_mode(k_id) is None
    finally:
        await service.aclose()
        await world.aclose()
        await http.aclose()


@pytest.mark.asyncio
async def test_suppress_capture_if_scrapecreators_eligible_scopes_to_project_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Default-enabled ScrapeCreators only suppresses AUTO capture when the project holds access."""
    from polyweb.infrastructure.observability import (
        NO_OP_OBSERVABILITY,
        _payload_capture_allowed,
        bind_trace_capture,
        use_observability,
    )
    from polyweb.models.contracts import RoutingMode, RoutingPreference, SearchRequest
    from polyweb.models.projects import ProjectTracePolicy, TraceDetailPolicy
    from polyweb.services.provider_runtime import suppress_capture_if_scrapecreators_eligible

    full = ProjectTracePolicy(detail=TraceDetailPolicy.FULL)

    async def _suppressed(repo: SQLiteRepository | None, req: SearchRequest) -> bool:
        with use_observability(NO_OP_OBSERVABILITY):
            bind_trace_capture(full)
            await suppress_capture_if_scrapecreators_eligible(repo, req)
            return not _payload_capture_allowed()

    world = await build_execution_world(tmp_path, monkeypatch, provider="exa")
    try:
        pid = world.project.project_id
        auto_req = SearchRequest(query="q", project_id=pid)
        assert await _suppressed(world.repository, auto_req) is False
        assert await _suppressed(world.repository, SearchRequest(query="q")) is False
        assert await _suppressed(None, auto_req) is False
        pin_req = SearchRequest(
            query="q",
            project_id=pid,
            routing=RoutingPreference(mode=RoutingMode.REQUIRE, providers=("scrapecreators",)),
        )
        assert await _suppressed(None, pin_req) is True
        exa_only = SearchRequest(
            query="q",
            project_id=pid,
            routing=RoutingPreference(mode=RoutingMode.REQUIRE, providers=("exa",)),
        )
        assert await _suppressed(world.repository, exa_only) is False
    finally:
        await world.aclose()

    sc_world = await build_execution_world(tmp_path / "sc", monkeypatch, provider="scrapecreators")
    try:
        sc_pid = sc_world.project.project_id
        assert (
            await _suppressed(sc_world.repository, SearchRequest(query="q", project_id=sc_pid))
            is True
        )
        assert await _suppressed(sc_world.repository, SearchRequest(query="q")) is True
    finally:
        await sc_world.aclose()
