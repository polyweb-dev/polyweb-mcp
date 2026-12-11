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
    cache: MagicMock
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
    monkeypatch.setattr(mcp_server, "LimitSyncService", lambda *_args: MagicMock(name="sync"))
    execution = MagicMock(name="execution")
    execution.aclose = AsyncMock()
    cache = MagicMock(name="cache")
    monkeypatch.setattr(mcp_server, "build_execution_cache", MagicMock(return_value=cache))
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
        cache=cache,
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
        cache=generation.cache,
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
    fake_cache = MagicMock(name="cache")
    monkeypatch.setattr(mcp_server, "ExecutionService", execution_type)
    monkeypatch.setattr(mcp_server, "build_execution_cache", MagicMock(return_value=fake_cache))
    repository = MagicMock(spec=SQLiteRepository) if has_repository else None
    store = MagicMock(spec=EncryptedDbSecretStore) if has_store else None

    built = mcp_server._local_execution(repository, store, host_locally=host_locally)

    assert (built is service) is hosts
    if hosts:
        execution_type.assert_called_once_with(
            repository=repository,
            secret_store=store,
            host_authority=True,
            cache=fake_cache,
        )
    else:
        execution_type.assert_not_called()
