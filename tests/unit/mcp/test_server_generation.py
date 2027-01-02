"""Owned MCP generation: what one build publishes, and what a failed build releases."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

import polyweb.mcp.server as mcp_server
from polyweb.infrastructure.encrypted_store import EncryptedDbSecretStore
from polyweb.infrastructure.observability import NO_OP_OBSERVABILITY
from polyweb.persistence.storage import SQLiteRepository


@dataclass
class _Generation:
    """The collaborators one owned generation build talks to, as recording fakes."""

    repository: MagicMock
    open_repository: AsyncMock
    client: MagicMock
    store: MagicMock
    limits: MagicMock
    execution: MagicMock
    execution_service: MagicMock
    observability: object
    build_observability: MagicMock
    initialize_configs: AsyncMock
    close_adapters: AsyncMock
    clear_config_cache: MagicMock
    clear_quota_poll_cache: MagicMock

    def configure(
        self, monkeypatch: pytest.MonkeyPatch, *, authority: str | None, standalone: bool
    ) -> None:
        settings = mcp_server.get_settings().model_copy(
            update={"execution_authority_url": authority, "execution_mcp_standalone": standalone}
        )
        monkeypatch.setattr(mcp_server, "get_settings", lambda: settings)


def _state(repository: Any = None, secret_store: Any = None) -> Any:
    return cast(
        Any,
        {
            "repository": repository,
            "client": None,
            "routes": None,
            "secret_store": secret_store,
            "limits": None,
            "limits_sync": None,
            "limits_task": None,
            "limits_stop": None,
            "execution": None,
            "forwarder": None,
            "observability": NO_OP_OBSERVABILITY,
        },
    )


@pytest.fixture
def generation(monkeypatch: pytest.MonkeyPatch) -> _Generation:
    repository = MagicMock(spec=SQLiteRepository)
    repository.database_path = Path("/owned/polyweb.db")
    repository.close = AsyncMock()
    open_repository = AsyncMock(return_value=repository)
    monkeypatch.setattr(mcp_server.SQLiteRepository, "open", open_repository)
    monkeypatch.setattr(mcp_server, "resolve_database_path", lambda value: Path(f"/db/{value}"))
    client = MagicMock(name="client")
    monkeypatch.setattr(mcp_server, "create_async_client", lambda: client)
    store = MagicMock(spec=EncryptedDbSecretStore)
    monkeypatch.setattr(mcp_server, "_encrypted_store", lambda _repository: store)
    initialize_configs = AsyncMock()
    monkeypatch.setattr(mcp_server, "initialize_provider_configs", initialize_configs)
    limits = MagicMock(name="limits")
    limits.initialize = AsyncMock()
    monkeypatch.setattr(mcp_server, "ProviderLimitsService", lambda _store: limits)
    monkeypatch.setattr(
        mcp_server, "LimitSyncService", lambda *_args, **_kwargs: MagicMock(name="sync")
    )
    purger = MagicMock(name="purger")
    purger.run = AsyncMock()
    monkeypatch.setattr(mcp_server, "RateAttemptPurgeService", lambda *_args, **_kwargs: purger)
    execution = MagicMock(name="execution")
    execution.aclose = AsyncMock()
    execution_service = MagicMock(return_value=execution)
    monkeypatch.setattr(mcp_server, "ExecutionService", execution_service)
    observability = object()
    build_observability = MagicMock(return_value=observability)
    monkeypatch.setattr(mcp_server, "build_observability", build_observability)
    close_adapters = AsyncMock()
    monkeypatch.setattr(mcp_server, "close_adapters", close_adapters)
    clear_config_cache = MagicMock()
    monkeypatch.setattr(mcp_server, "clear_config_cache", clear_config_cache)
    clear_quota_poll_cache = MagicMock()
    monkeypatch.setattr(mcp_server, "clear_quota_poll_cache", clear_quota_poll_cache)
    return _Generation(
        repository=repository,
        open_repository=open_repository,
        client=client,
        store=store,
        limits=limits,
        execution=execution,
        execution_service=execution_service,
        observability=observability,
        build_observability=build_observability,
        initialize_configs=initialize_configs,
        close_adapters=close_adapters,
        clear_config_cache=clear_config_cache,
        clear_quota_poll_cache=clear_quota_poll_cache,
    )


async def test_owned_generation_opens_its_repository_and_publishes_every_cell(
    monkeypatch: pytest.MonkeyPatch, generation: _Generation
) -> None:
    generation.configure(monkeypatch, authority=None, standalone=False)
    state = _state()

    await mcp_server._build_generation(state, database="polyweb.db", owns_repository=True)

    generation.open_repository.assert_awaited_once_with(Path("/db/polyweb.db"))
    generation.initialize_configs.assert_awaited_once_with(generation.repository)
    assert state["repository"] is generation.repository
    assert state["secret_store"] is generation.store
    assert state["client"] is generation.client
    assert state["routes"] == []
    assert state["limits"] is generation.limits
    assert isinstance(state["limits_stop"], asyncio.Event)
    assert not state["limits_stop"].is_set()
    # An explicit database hosts the execution authority in process.
    assert state["execution"] is generation.execution
    generation.execution_service.assert_called_once_with(
        repository=generation.repository,
        secret_store=generation.store,
        client=generation.client,
        limits=generation.limits,
    )
    # The trace runtime writes into the repository the generation just opened.
    assert state["observability"] is generation.observability
    assert generation.build_observability.call_args.kwargs == {
        "database": Path("/owned/polyweb.db")
    }


@pytest.mark.parametrize(
    ("authority", "standalone", "database", "hosts_execution"),
    [
        (None, True, None, True),
        (None, False, "polyweb.db", True),
        (None, False, None, False),
        ("http://api:8001", True, "polyweb.db", False),
    ],
    ids=["standalone", "explicit-database", "no-opt-in", "forwarded"],
)
async def test_owned_generation_hosts_execution_only_without_an_authority_and_with_opt_in(
    monkeypatch: pytest.MonkeyPatch,
    generation: _Generation,
    authority: str | None,
    standalone: bool,
    database: str | None,
    hosts_execution: bool,
) -> None:
    generation.configure(monkeypatch, authority=authority, standalone=standalone)
    state = _state()

    await mcp_server._build_generation(state, database=database, owns_repository=True)

    assert (state["execution"] is generation.execution) is hosts_execution
    assert generation.execution_service.called is hosts_execution
    # Every topology still publishes the generation it built.
    assert state["client"] is generation.client
    assert state["routes"] == []


async def test_borrowed_repository_is_reused_not_reopened(
    monkeypatch: pytest.MonkeyPatch, generation: _Generation
) -> None:
    generation.configure(monkeypatch, authority=None, standalone=True)
    borrowed = MagicMock(spec=SQLiteRepository)
    borrowed.database_path = Path("/borrowed/polyweb.db")
    state = _state(repository=borrowed)

    await mcp_server._build_generation(state, database=None, owns_repository=False)

    generation.open_repository.assert_not_awaited()
    assert state["repository"] is borrowed
    generation.initialize_configs.assert_awaited_once_with(borrowed)
    assert generation.execution_service.call_args.kwargs["repository"] is borrowed
    assert generation.build_observability.call_args.kwargs == {
        "database": Path("/borrowed/polyweb.db")
    }


async def test_generation_without_a_repository_builds_no_store_limits_or_execution(
    monkeypatch: pytest.MonkeyPatch, generation: _Generation
) -> None:
    generation.configure(monkeypatch, authority=None, standalone=True)
    state = _state()

    await mcp_server._build_generation(state, database=None, owns_repository=False)

    generation.initialize_configs.assert_not_awaited()
    assert state["secret_store"] is None
    assert state["limits"] is None
    assert state["execution"] is None
    assert generation.build_observability.call_args.kwargs == {"database": None}
    assert state["client"] is generation.client


async def test_failed_owned_build_releases_everything_it_opened(
    monkeypatch: pytest.MonkeyPatch, generation: _Generation
) -> None:
    generation.configure(monkeypatch, authority=None, standalone=True)
    state = _state()
    stops: list[asyncio.Event] = []

    def fail_after_execution(*_args: Any, **_kwargs: Any) -> object:
        stops.append(state["limits_stop"])
        raise RuntimeError("trace runtime failed")

    generation.build_observability.side_effect = fail_after_execution

    with pytest.raises(RuntimeError, match="trace runtime failed"):
        await mcp_server._build_generation(state, database=None, owns_repository=True)

    generation.execution.aclose.assert_awaited_once()
    assert stops[0].is_set()
    generation.close_adapters.assert_awaited_once_with([], generation.client)
    # No partial generation stays published for the next session enter.
    for cell in ("execution", "limits", "limits_sync", "limits_stop", "client", "routes"):
        assert state[cell] is None, cell
    # The repository this build opened is closed, not left for the next enter
    # to overwrite (it would leak its engine and its cached provider configs).
    generation.repository.close.assert_awaited_once()
    generation.clear_config_cache.assert_called_once_with(generation.repository)
    assert state["repository"] is None
    assert state["secret_store"] is None


async def test_failed_build_keeps_a_borrowed_repository_open(
    monkeypatch: pytest.MonkeyPatch, generation: _Generation
) -> None:
    generation.configure(monkeypatch, authority=None, standalone=True)
    borrowed = MagicMock(spec=SQLiteRepository)
    borrowed.database_path = Path("/borrowed/polyweb.db")
    borrowed.close = AsyncMock()
    state = _state(repository=borrowed)
    generation.build_observability.side_effect = RuntimeError("trace runtime failed")

    with pytest.raises(RuntimeError, match="trace runtime failed"):
        await mcp_server._build_generation(state, database=None, owns_repository=False)

    borrowed.close.assert_not_awaited()
    generation.clear_config_cache.assert_not_called()
    assert state["repository"] is borrowed
    generation.execution.aclose.assert_awaited_once()
    generation.close_adapters.assert_awaited_once_with([], generation.client)


async def test_failure_before_execution_closes_the_client_and_builds_no_execution(
    monkeypatch: pytest.MonkeyPatch, generation: _Generation
) -> None:
    generation.configure(monkeypatch, authority=None, standalone=True)
    generation.initialize_configs.side_effect = OSError("config table unreadable")
    state = _state()

    with pytest.raises(OSError, match="config table unreadable"):
        await mcp_server._build_generation(state, database=None, owns_repository=True)

    generation.execution_service.assert_not_called()
    generation.execution.aclose.assert_not_awaited()
    generation.close_adapters.assert_awaited_once_with([], generation.client)
    generation.repository.close.assert_awaited_once()
    assert state["client"] is None
    assert state["repository"] is None


@pytest.mark.parametrize("authority", [None, ""])
def test_no_forwarder_without_an_authority_url(authority: str | None) -> None:
    assert mcp_server._execution_forwarder(authority, mcp_server.get_settings()) is None


def test_forwarder_targets_the_authority_with_the_configured_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built = MagicMock(name="forwarder")
    forwarder_type = MagicMock(return_value=built)
    monkeypatch.setattr(mcp_server, "ExecutionForwarder", forwarder_type)
    settings = mcp_server.get_settings().model_copy(
        update={"execution_forward_timeout_seconds": 7.5}
    )

    assert mcp_server._execution_forwarder("http://api:8001", settings) is built
    forwarder_type.assert_called_once_with("http://api:8001", timeout_seconds=7.5)


def test_trace_database_prefers_the_open_repository_then_an_explicit_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mcp_server, "resolve_database_path", lambda value: Path(f"/db/{value}"))
    repository = MagicMock(spec=SQLiteRepository)
    repository.database_path = Path("/open/polyweb.db")

    assert mcp_server._trace_database(repository, "other.db") == Path("/open/polyweb.db")
    assert mcp_server._trace_database(None, "other.db") == Path("/db/other.db")
    # Neither: tracing stays a no-op rather than writing a default database.
    assert mcp_server._trace_database(None, None) is None


@pytest.mark.parametrize(
    ("has_repository", "has_store", "host_locally", "hosts"),
    [
        (True, True, True, True),
        (False, True, True, False),
        (True, False, True, False),
        (True, True, False, False),
    ],
)
def test_local_execution_needs_repository_store_and_a_local_topology(
    monkeypatch: pytest.MonkeyPatch,
    has_repository: bool,
    has_store: bool,
    host_locally: bool,
    hosts: bool,
) -> None:
    service = MagicMock(name="execution")
    execution_type = MagicMock(return_value=service)
    monkeypatch.setattr(mcp_server, "ExecutionService", execution_type)
    repository = MagicMock(spec=SQLiteRepository) if has_repository else None
    store = MagicMock(spec=EncryptedDbSecretStore) if has_store else None

    built = mcp_server._local_execution(repository, store, host_locally=host_locally)

    assert (built is service) is hosts
    if hosts:
        execution_type.assert_called_once_with(
            repository=repository, secret_store=store, host_authority=True
        )
    else:
        execution_type.assert_not_called()


async def test_owned_generation_teardown_does_not_clobber_concurrent_next_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent s1.__aexit__ + s2.__aenter__ during purge cancellation keeps Gen 2 intact."""
    settings = mcp_server.get_settings().model_copy(
        update={"execution_authority_url": None, "execution_mcp_standalone": True}
    )
    monkeypatch.setattr(mcp_server, "get_settings", lambda: settings)
    monkeypatch.setattr(mcp_server, "resolve_database_path", lambda v: Path(f"/db/{v}"))
    monkeypatch.setattr(mcp_server, "initialize_provider_configs", AsyncMock())
    monkeypatch.setattr(mcp_server, "close_adapters", AsyncMock())
    monkeypatch.setattr(mcp_server, "clear_config_cache", MagicMock())
    monkeypatch.setattr(mcp_server, "clear_quota_poll_cache", MagicMock())
    monkeypatch.setattr(mcp_server.DEFAULT_USE_RECORDER, "drain", AsyncMock())

    gens: list[dict[str, Any]] = []
    for idx in (1, 2):
        repo = MagicMock(spec=SQLiteRepository, name=f"repo{idx}")
        repo.database_path = Path(f"/owned/gen{idx}.db")
        repo.close = AsyncMock()
        limits = MagicMock(name=f"limits{idx}")
        limits.initialize = AsyncMock()
        execution = MagicMock(name=f"exec{idx}")
        execution.aclose = AsyncMock()
        obs = MagicMock(name=f"obs{idx}")
        gens.append(
            {
                "repo": repo,
                "client": MagicMock(name=f"client{idx}"),
                "store": MagicMock(spec=EncryptedDbSecretStore, name=f"store{idx}"),
                "limits": limits,
                "sync": MagicMock(name=f"sync{idx}"),
                "execution": execution,
                "obs": obs,
            }
        )

    gen_open = iter(gens)
    current: dict[str, Any] = {}

    async def open_repo(_path: Path) -> Any:
        current.clear()
        current.update(next(gen_open))
        return current["repo"]

    monkeypatch.setattr(mcp_server.SQLiteRepository, "open", open_repo)
    clients = iter([gens[0]["client"], gens[1]["client"]])
    monkeypatch.setattr(mcp_server, "create_async_client", lambda: next(clients))
    monkeypatch.setattr(mcp_server, "_encrypted_store", lambda _r: current["store"])
    monkeypatch.setattr(mcp_server, "ProviderLimitsService", lambda _s: current["limits"])
    monkeypatch.setattr(mcp_server, "LimitSyncService", lambda *_a, **_kw: current["sync"])
    monkeypatch.setattr(mcp_server, "ExecutionService", lambda **_k: current["execution"])
    monkeypatch.setattr(mcp_server, "build_observability", lambda *_a, **_k: current["obs"])

    gen1_cancelling = asyncio.Event()
    release_gen1_cancel = asyncio.Event()
    gen2_running = asyncio.Event()
    purge_runs = 0

    class _StubPurger:
        def __init__(self, _repo: Any) -> None:
            nonlocal purge_runs
            purge_runs += 1
            self._gen = purge_runs

        async def run(self, stop: asyncio.Event) -> None:
            if self._gen == 1:
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    gen1_cancelling.set()
                    await release_gen1_cancel.wait()
                    raise
            else:
                gen2_running.set()
                await stop.wait()

    monkeypatch.setattr(mcp_server, "RateAttemptPurgeService", _StubPurger)

    state = _state()
    lifecycle = mcp_server._SessionLifecycle(
        state,
        owns_client=True,
        owns_repository=True,
        repository=None,
        routes=None,
        database="polyweb.db",
    )

    s1 = lifecycle.lifespan(MagicMock())
    await s1.__aenter__()
    gen1_task = state["limits_task"]
    assert gen1_task is not None and not gen1_task.done()

    # Begin s1 teardown; pause deterministically while s1 awaits cancellation of Gen 1's purge task.
    exit1 = asyncio.create_task(s1.__aexit__(None, None, None))
    await asyncio.wait_for(gen1_cancelling.wait(), timeout=2.0)

    # Concurrently enter s2 while Gen 1 is mid-teardown.
    s2 = lifecycle.lifespan(MagicMock())
    await s2.__aenter__()
    await asyncio.wait_for(gen2_running.wait(), timeout=2.0)
    gen2_task = state["limits_task"]
    assert gen2_task is not None and gen2_task is not gen1_task

    # Finish s1 teardown and verify Gen 2's cells and live purge task remain completely intact.
    release_gen1_cancel.set()
    await asyncio.wait_for(exit1, timeout=2.0)

    assert gen1_task.done()
    gens[0]["repo"].close.assert_awaited_once()
    gens[0]["execution"].aclose.assert_awaited_once()
    gens[0]["obs"].shutdown.assert_called_once()

    assert state["repository"] is gens[1]["repo"]
    assert state["client"] is gens[1]["client"]
    assert state["routes"] == []
    assert state["secret_store"] is gens[1]["store"]
    assert state["limits"] is gens[1]["limits"]
    assert state["limits_sync"] is gens[1]["sync"]
    assert state["limits_stop"] is not None and not state["limits_stop"].is_set()
    assert state["limits_task"] is gen2_task and not gen2_task.done()
    assert state["execution"] is gens[1]["execution"]
    assert state["observability"] is gens[1]["obs"]
    gens[1]["repo"].close.assert_not_awaited()
    gens[1]["execution"].aclose.assert_not_awaited()

    # Cleanly exit s2: Gen 2's purge task cancels cleanly with zero pending purge tasks orphaned.
    await s2.__aexit__(None, None, None)
    assert gen2_task.done()
    gens[1]["repo"].close.assert_awaited_once()
    gens[1]["execution"].aclose.assert_awaited_once()
    gens[1]["obs"].shutdown.assert_called_once()
    for cell in (
        "repository",
        "client",
        "routes",
        "secret_store",
        "limits",
        "limits_sync",
        "limits_stop",
        "limits_task",
        "execution",
    ):
        assert state[cell] is None, cell
    assert state["observability"] is NO_OP_OBSERVABILITY
    leftover = [
        t
        for t in asyncio.all_tasks()
        if t.get_name() == "polyweb-rate-attempt-purge" and not t.done()
    ]
    assert leftover == []
