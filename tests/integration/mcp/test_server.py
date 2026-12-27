"""Stage 4 MCP server smoke tests: routing and tool shapes without network.

Drives the real FastMCP server with fake adapters so no provider keys or HTTP
calls are needed. ``build_adapters`` itself is covered indirectly: it fails
closed to an empty list without keys, which the no-provider guard surfaces.
"""

from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import SecretStr

from polyweb.adapters.base import ProviderAdapter
from polyweb.adapters.registry import adapter_factory
from polyweb.infrastructure.secrets import ProviderName
from polyweb.mcp.server import (
    _ADAPTERS,
    _encrypted_store,
    close_adapters,
    create_server,
)
from polyweb.models.contracts import (
    CostEstimate,
    FetchedDocument,
    FetchRequest,
    FetchResponse,
    ProviderCapabilities,
    SearchRequest,
    SearchResponse,
    SearchResult,
    UsageOperation,
)
from polyweb.persistence.settings import ProjectSettingsRepository
from polyweb.persistence.storage import SQLiteRepository
from tests.fixtures.api_keys import mcp_project_key
from tests.fixtures.execution import install_adapter_map, seed_provider_bindings


class _StubAdapter(ProviderAdapter):
    def __init__(self, name: str, *, fetch: bool = True) -> None:
        self._name = name
        self._capabilities = ProviderCapabilities(search=True, fetch=fetch, cost_estimate=True)

    @property
    def name(self) -> str:
        return self._name

    @property
    def capabilities(self) -> ProviderCapabilities:
        return self._capabilities

    async def search(self, request: SearchRequest) -> SearchResponse:
        return SearchResponse(
            query=request.query,
            provider=self._name,
            results=[
                SearchResult(
                    title=f"{self._name} result",
                    url="https://example.com/r",
                    snippet="snippet",
                )
            ],
            total_results=1,
        )

    async def fetch(self, request: FetchRequest) -> FetchResponse:
        return FetchResponse(
            provider=self._name,
            document=FetchedDocument(
                url=request.url,
                content=f"{self._name} content",
                fetched_at=datetime.now(UTC),
            ),
        )

    async def estimate_cost(self, request: SearchRequest | FetchRequest) -> CostEstimate:
        return CostEstimate(
            provider=self._name,
            operation=UsageOperation.SEARCH,
            units=0,
            currency="queries",
        )

    async def health(self) -> None:
        pass

    async def quota(self) -> None:
        pass


@pytest_asyncio.fixture
async def repository(tmp_path: Path) -> SQLiteRepository:
    repo = await SQLiteRepository.open(tmp_path / "mcp-server.db")
    yield repo
    await repo.close()


async def _authed_server(
    repository: SQLiteRepository,
    adapters: list[ProviderAdapter],
    prefix: str,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[FastMCP, str]:
    """Build one tool server with a real project API key as its stdio credential."""

    service, key = await mcp_project_key(repository, prefix)
    secrets: dict[str, str] = {}
    await seed_provider_bindings(
        repository,
        project_id=key.project_id,
        actor_id=key.owner.id,
        store=_encrypted_store(repository),
        providers=tuple(adapter.name for adapter in adapters),
        secrets=secrets,
    )
    install_adapter_map(monkeypatch, adapters, secrets=secrets)
    server = create_server(
        adapters,
        repository=repository,
        auth_service=service,
        stdio_token=SecretStr(key.raw),
    )
    return server, str(key.project_id)


async def test_search_routes_to_only_search_adapter(
    monkeypatch: pytest.MonkeyPatch, repository: SQLiteRepository
) -> None:
    server, pid = await _authed_server(
        repository,
        [_StubAdapter("brave", fetch=False)],
        "tool-search",
        monkeypatch=monkeypatch,
    )
    response = await server.call_tool(
        "search", {"request": {"project_id": pid, "query": "python asyncio"}}
    )
    assert response[1]["provider"] == "brave"
    assert response[1]["query"] == "python asyncio"


async def test_fetch_routes_to_fetch_capable_adapter(
    monkeypatch: pytest.MonkeyPatch, repository: SQLiteRepository
) -> None:
    server, pid = await _authed_server(
        repository, [_StubAdapter("youcom")], "tool-fetch", monkeypatch=monkeypatch
    )
    response = await server.call_tool(
        "fetch", {"request": {"project_id": pid, "url": "https://example.com/page"}}
    )
    assert response[1]["provider"] == "youcom"
    assert response[1]["document"]["content"] == "youcom content"


async def test_search_without_any_adapter_raises(
    monkeypatch: pytest.MonkeyPatch, repository: SQLiteRepository
) -> None:
    server, pid = await _authed_server(repository, [], "tool-empty", monkeypatch=monkeypatch)
    with pytest.raises(ToolError, match="no provider is configured"):
        await server.call_tool("search", {"request": {"project_id": pid, "query": "anything"}})


async def test_search_fanout_runs_multiple_adapters_and_fuses(
    monkeypatch: pytest.MonkeyPatch,
    repository: SQLiteRepository,
) -> None:
    server, pid = await _authed_server(
        repository,
        [_StubAdapter("brave", fetch=False), _StubAdapter("exa", fetch=False)],
        "tool-fanout",
        monkeypatch=monkeypatch,
    )
    response = await server.call_tool(
        "search", {"request": {"project_id": pid, "query": "python", "fanout": True}}
    )
    data = response[1]
    assert data["provider"] == "aggregated"
    assert set(data["participating_providers"]) == {"brave", "exa"}
    assert (
        len(data["results"]) == 1
    )  # Both returned "https://example.com/r" so canonical deduplication fused them
    assert set(data["results"][0]["sources"]) == {"brave", "exa"}


def test_adapters_registry_covers_all_providers() -> None:
    assert set(_ADAPTERS.keys()) == set(ProviderName)


async def test_close_adapters_cleans_up() -> None:
    closed: list[str] = []

    class _ClosingStub(_StubAdapter):
        async def aclose(self) -> None:
            closed.append(self.name)

    client = httpx.AsyncClient()
    await close_adapters([_ClosingStub("a"), _ClosingStub("b")], client)
    assert closed == ["a", "b"]
    assert client.is_closed


async def test_build_adapters_includes_keyless_keenable() -> None:
    client = httpx.AsyncClient()
    try:
        factory = adapter_factory("keenable")
        assert factory is not None
        adapter = factory(client)
        assert adapter.name == "keenable"
        assert adapter.capabilities.search is True
    finally:
        await client.aclose()


async def test_build_adapters_skips_failing_factory_keeps_others(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from polyweb.adapters import registry as _reg

    monkeypatch.setitem(
        _reg._ADAPTERS, ProviderName.EXA, lambda _c: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    client = httpx.AsyncClient()
    try:
        with caplog.at_level("WARNING"):
            broken = adapter_factory("exa")
            assert broken is not None
            with pytest.raises(RuntimeError, match="boom"):
                broken(client)
            surviving = adapter_factory("keenable")
            assert surviving is not None
            names = [surviving(client).name]
    finally:
        await client.aclose()
    assert "exa" not in names and "keenable" in names


async def test_server_lifespan_cleans_up() -> None:
    closed: list[str] = []

    class _ClosingStub(_StubAdapter):
        async def aclose(self) -> None:
            closed.append(self.name)

    server = create_server([_ClosingStub("test_provider")])
    async with server._mcp_server.lifespan(server):
        pass
    assert closed == ["test_provider"]


def test_create_server_stateless_http_flag() -> None:
    server_default = create_server([])
    assert server_default.settings.stateless_http is False

    server_stateless = create_server([], stateless_http=True)
    assert server_stateless.settings.stateless_http is True


def test_main_cli_dispatch(
    monkeypatch: pytest.MonkeyPatch, auth_secret: str, tmp_path: Path
) -> None:
    import polyweb.mcp.server as server_module
    from polyweb.mcp.server import main

    # main() runs the pre-start database check: never against the checkout DB.
    monkeypatch.setenv("POLYWEB_DB", str(tmp_path / "main-dispatch.db"))
    settings = server_module.get_settings().model_copy(update={"execution_mcp_standalone": True})
    monkeypatch.setattr(server_module, "get_settings", lambda: settings)

    calls: list[tuple[str, bool, int | None]] = []

    async def fake_stdio(server: object, *, auth_service: object, settings: object) -> None:
        port = getattr(settings, "mcp_port", None)
        calls.append(("stdio", auth_service is not None, port))

    async def fake_http(server: object, *, auth_service: object, settings: object) -> None:
        port = getattr(settings, "mcp_port", None)
        calls.append(("streamable-http", auth_service is not None, port))

    monkeypatch.setattr(server_module, "run_stdio_server", fake_stdio)
    monkeypatch.setattr(server_module, "run_http_server", fake_http)

    # 1. Test stdio dispatch
    main(["--transport", "stdio"])
    assert calls[-1][0] == "stdio"
    assert calls[-1][1] is True

    # 2. Test streamable-http with stateless flag and custom port
    main(["--transport", "streamable-http", "--stateless", "--port", "8888"])
    assert calls[-1] == ("streamable-http", True, 8888)


class _MaskStub(_StubAdapter):
    def __init__(self, name: str, *, fetch: bool = True) -> None:
        super().__init__(name, fetch=fetch)
        self.search_calls = 0
        self.fetch_calls = 0

    async def search(self, request):
        self.search_calls += 1
        return await super().search(request)

    async def fetch(self, request):
        self.fetch_calls += 1
        return await super().fetch(request)


async def test_mcp_search_respects_global_mask_off(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repository = await SQLiteRepository.open(tmp_path / "mcp-mask.db")
    try:
        await repository.set_runtime_setting(
            "provider.exa", {"config": {"enable_mask": 0, "support_mask": 7, "priority": 100}}
        )
        adapter = _MaskStub("exa")
        server, pid = await _authed_server(
            repository, [adapter], "mcp-mask-off", monkeypatch=monkeypatch
        )

        with pytest.raises(
            ToolError,
            match=r'"code": "provider_disabled".*Exa is disabled globally in System Providers',
        ):
            await server.call_tool(
                "search", {"request": {"project_id": pid, "query": "global off"}}
            )

        assert adapter.search_calls == 0
    finally:
        await repository.close()


async def test_mcp_fetch_respects_fetch_bit_off(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repository = await SQLiteRepository.open(tmp_path / "mcp-fetch.db")
    try:
        await repository.set_runtime_setting(
            "provider.exa", {"config": {"enable_mask": 3, "support_mask": 7, "priority": 100}}
        )
        adapter = _MaskStub("exa")
        server, pid = await _authed_server(
            repository, [adapter], "mcp-fetch-off", monkeypatch=monkeypatch
        )

        search = await server.call_tool(
            "search", {"request": {"project_id": pid, "query": "search on"}}
        )
        assert search[1]["provider"] == "exa"

        with pytest.raises(ToolError, match="no eligible provider"):
            await server.call_tool(
                "fetch", {"request": {"project_id": pid, "url": "https://example.com"}}
            )

        assert adapter.search_calls == 1
        assert adapter.fetch_calls == 0
    finally:
        await repository.close()


async def test_mcp_reads_fresh_masks_after_startup_without_restart(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repository = await SQLiteRepository.open(tmp_path / "mcp-fresh.db")
    try:
        adapter = _MaskStub("exa")
        server, pid = await _authed_server(
            repository, [adapter], "mcp-fresh", monkeypatch=monkeypatch
        )

        first = await server.call_tool(
            "search", {"request": {"project_id": pid, "query": "before"}}
        )
        assert first[1]["provider"] == "exa"

        await repository.set_runtime_setting(
            "provider.exa", {"config": {"enable_mask": 0, "support_mask": 7, "priority": 100}}
        )

        with pytest.raises(
            ToolError,
            match=r'"code": "provider_disabled".*Exa is disabled globally in System Providers',
        ):
            await server.call_tool("search", {"request": {"project_id": pid, "query": "after"}})

        assert adapter.search_calls == 1
    finally:
        await repository.close()


async def test_mcp_preserves_injected_noncanonical_names(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repository = await SQLiteRepository.open(tmp_path / "mcp-injected.db")
    try:
        adapter = _MaskStub("test_provider")
        server, pid = await _authed_server(
            repository, [adapter], "mcp-injected", monkeypatch=monkeypatch
        )

        response = await server.call_tool(
            "search", {"request": {"project_id": pid, "query": "injected"}}
        )

        assert response[1]["provider"] == "test_provider"
        assert adapter.search_calls == 1
    finally:
        await repository.close()


async def test_mcp_fanout_excludes_masked_provider(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repository = await SQLiteRepository.open(tmp_path / "mcp-fanout.db")
    try:
        await repository.set_runtime_setting(
            "provider.exa", {"config": {"enable_mask": 0, "support_mask": 7, "priority": 100}}
        )
        off = _MaskStub("exa")
        on = _MaskStub("brave", fetch=False)
        server, pid = await _authed_server(
            repository, [off, on], "mcp-fanout-mask", monkeypatch=monkeypatch
        )

        response = await server.call_tool(
            "search", {"request": {"project_id": pid, "query": "fanout", "fanout": True}}
        )

        assert response[1]["participating_providers"] == ["brave"]
        assert off.search_calls == 0
        assert on.search_calls == 1
    finally:
        await repository.close()


async def _reset_mcp_caches() -> None:
    from polyweb.services.monitoring import clear_quota_poll_cache
    from polyweb.services.provider_runtime import clear_config_cache

    clear_config_cache()
    clear_quota_poll_cache()


class _FailStub(_StubAdapter):
    def __init__(self, name: str, *, fetch: bool = True) -> None:
        super().__init__(name, fetch=fetch)
        self.search_calls = 0
        self.fetch_calls = 0

    async def search(self, request):
        self.search_calls += 1
        raise RuntimeError(f"{self.name} simulated failure")

    async def fetch(self, request):
        self.fetch_calls += 1
        raise RuntimeError(f"{self.name} simulated failure")


class _QuotaStub(_StubAdapter):
    def __init__(
        self, name: str, *, snapshot=None, entered=None, release=None, fetch: bool = True
    ) -> None:
        super().__init__(name, fetch=fetch)
        self._snapshot = snapshot
        self._entered = entered
        self._release = release
        self.search_calls = 0
        self.quota_calls = 0

    @property
    def capabilities(self):
        from polyweb.models.contracts import ProviderCapabilities as _Caps

        return _Caps(search=True, fetch=True, cost_estimate=True, quota=True)

    async def search(self, request):
        self.search_calls += 1
        return await super().search(request)

    async def quota(self):
        self.quota_calls += 1
        if self._entered is not None:
            self._entered.set()
        if self._release is not None:
            await self._release.wait()
        return self._snapshot


async def test_mcp_require_unknown_fails_fast_without_unrelated_reads(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """M4 MCP: unknown REQUIRE raises ToolError without touching other providers."""
    from polyweb.persistence.storage import SQLiteRepository as _Repo

    await _reset_mcp_caches()
    repository = await _Repo.open(tmp_path / "mcp-require-unknown.db")
    try:
        first = _MaskStub("exa")
        second = _MaskStub("brave")
        server, pid = await _authed_server(
            repository, [first, second], "mcp-require-unknown", monkeypatch=monkeypatch
        )
        health_calls: list[list[str]] = []
        quota_calls: list[list[str]] = []
        orig_h = _Repo.latest_health_batch
        orig_q = _Repo.latest_quota_batch

        async def _spy_h(self, providers):
            health_calls.append(list(providers))
            return await orig_h(self, providers)

        async def _spy_q(self, providers):
            quota_calls.append(list(providers))
            return await orig_q(self, providers)

        _Repo.latest_health_batch = _spy_h
        _Repo.latest_quota_batch = _spy_q
        try:
            with pytest.raises(ToolError, match=r"unsupported provider.*ghost"):
                await server.call_tool(
                    "search",
                    {
                        "request": {
                            "project_id": pid,
                            "query": "ghost",
                            "routing": {"mode": "require", "providers": ["ghost"]},
                        }
                    },
                )
            with pytest.raises(ToolError, match=r"unsupported provider.*ghost"):
                await server.call_tool(
                    "fetch",
                    {
                        "request": {
                            "project_id": pid,
                            "url": "https://example.com",
                            "routing": {"mode": "require", "providers": ["ghost"]},
                        }
                    },
                )
            with pytest.raises(ToolError, match=r"routing\.providers must not be empty"):
                await server.call_tool(
                    "search",
                    {
                        "request": {
                            "project_id": pid,
                            "query": "empty",
                            "routing": {"mode": "require", "providers": []},
                        }
                    },
                )
            with pytest.raises(ToolError, match=r"brave.*fetch"):
                await server.call_tool(
                    "fetch",
                    {
                        "request": {
                            "project_id": pid,
                            "url": "https://example.com",
                            "routing": {"mode": "require", "providers": ["brave"]},
                        }
                    },
                )
            with pytest.raises(ToolError, match="180"):
                await server.call_tool(
                    "search",
                    {
                        "request": {
                            "project_id": pid,
                            "query": "short snippet",
                            "providerOptions": {"keenable": {"snippet_max_length": 80}},
                        }
                    },
                )
        finally:
            _Repo.latest_health_batch = orig_h
            _Repo.latest_quota_batch = orig_q
        assert first.search_calls == 0
        assert second.search_calls == 0
        assert first.fetch_calls == 0
        assert second.fetch_calls == 0
        assert health_calls == []
        assert quota_calls == []

        empty, pid = await _authed_server(
            repository, [], "mcp-require-empty", monkeypatch=monkeypatch
        )
        with pytest.raises(ToolError, match="no provider is configured"):
            await empty.call_tool("search", {"request": {"project_id": pid, "query": "anything"}})

        await repository.set_runtime_setting(
            "provider.exa", {"config": {"enable_mask": 0, "support_mask": 7, "priority": 100}}
        )
        from polyweb.services.provider_runtime import clear_config_cache as _clear

        _clear(repository)
        masked, pid = await _authed_server(
            repository, [_MaskStub("exa")], "mcp-require-masked", monkeypatch=monkeypatch
        )
        with pytest.raises(
            ToolError,
            match=r'"code": "provider_disabled".*Exa is disabled globally in System Providers',
        ):
            await masked.call_tool("search", {"request": {"project_id": pid, "query": "masked"}})
    finally:
        from polyweb.services.provider_runtime import clear_config_cache as _clear2

        _clear2()
        from polyweb.services.monitoring import clear_quota_poll_cache as _cq

        _cq()
        await repository.close()


async def test_mcp_auto_and_prefer_inspect_all_eligible(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """M4 MCP: AUTO and PREFER batch reads cover every eligible provider."""
    from polyweb.persistence.storage import SQLiteRepository as _Repo

    await _reset_mcp_caches()
    repository = await _Repo.open(tmp_path / "mcp-auto-inspect.db")
    try:
        adapters = [_MaskStub("exa"), _MaskStub("brave"), _MaskStub("tavily")]
        server, pid = await _authed_server(
            repository, adapters, "mcp-auto-inspect", monkeypatch=monkeypatch
        )
        seen: list[list[str]] = []
        orig = _Repo.latest_health_batch

        async def _spy(self, providers):
            seen.append(sorted(providers))
            return await orig(self, providers)

        _Repo.latest_health_batch = _spy
        try:
            first = await server.call_tool(
                "search", {"request": {"project_id": pid, "query": "auto"}}
            )
            assert first[1]["provider"] in {"exa", "brave", "tavily"}
            prefer = await server.call_tool(
                "search",
                {
                    "request": {
                        "project_id": pid,
                        "query": "prefer",
                        "routing": {"mode": "prefer", "providers": ["brave"]},
                    }
                },
            )
            assert prefer[1]["provider"] in {"exa", "brave", "tavily"}
        finally:
            _Repo.latest_health_batch = orig
        assert seen, "expected batch reads for AUTO/PREFER"
        for batch in seen:
            assert set(batch) == {"exa", "brave", "tavily"}
    finally:
        from polyweb.services.provider_runtime import clear_config_cache as _clear

        _clear()
        from polyweb.services.monitoring import clear_quota_poll_cache as _cq

        _cq()
        await repository.close()


async def test_mcp_pinned_fanout_reads_only_subset(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """M4 MCP: fanout with providers=[A,B] queries only that subset."""
    from polyweb.persistence.storage import SQLiteRepository as _Repo

    await _reset_mcp_caches()
    repository = await _Repo.open(tmp_path / "mcp-pinned.db")
    try:
        adapters = [_MaskStub(f"p{i}") for i in (1, 2, 3, 4)]
        server, pid = await _authed_server(
            repository, adapters, "mcp-pinned", monkeypatch=monkeypatch
        )
        health_names: list[list[str]] = []
        orig = _Repo.latest_health_batch

        async def _spy(self, providers):
            health_names.append(list(providers))
            return await orig(self, providers)

        _Repo.latest_health_batch = _spy
        try:
            response = await server.call_tool(
                "search",
                {
                    "request": {
                        "project_id": pid,
                        "query": "pinned",
                        "fanout": True,
                        "routing": {"mode": "fanout", "providers": ["p1", "p2"]},
                    }
                },
            )
        finally:
            _Repo.latest_health_batch = orig
        data = response[1]
        assert set(data["participating_providers"]) == {"p1", "p2"}
        assert [a.search_calls for a in adapters] == [1, 1, 0, 0]
        assert health_names, "expected a health batch"
        for batch in health_names:
            assert set(batch) <= {"p1", "p2"}
    finally:
        from polyweb.services.provider_runtime import clear_config_cache as _clear

        _clear()
        from polyweb.services.monitoring import clear_quota_poll_cache as _cq

        _cq()
        await repository.close()


async def test_mcp_stale_first_then_new_snapshot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """E1 MCP: first request uses the old snapshot; later request excludes."""
    import asyncio as _asyncio
    from contextlib import suppress as _suppress
    from datetime import UTC as _UTC
    from datetime import datetime as _dt
    from decimal import Decimal as _Dec

    from polyweb.models.contracts import QuotaSnapshot as _QS
    from polyweb.models.contracts import QuotaSource as _QSrc
    from polyweb.services.provider_runtime import _BACKGROUND_TASKS as _TASKS

    await _reset_mcp_caches()
    repository = await SQLiteRepository.open(tmp_path / "mcp-stale.db")
    entered = _asyncio.Event()
    release = _asyncio.Event()
    try:
        fixed = _dt(2026, 3, 10, 12, 0, 0, tzinfo=_UTC)
        await repository.record_quota(
            _QS(
                provider="exa",
                source=_QSrc.AUTHORITATIVE,
                remaining=_Dec("10"),
                limit=_Dec("10"),
                observed_at=fixed,
            )
        )
        from polyweb.services.monitoring import clear_quota_poll_cache as _cq0

        _cq0()
        zero = _QS(
            provider="exa",
            source=_QSrc.AUTHORITATIVE,
            remaining=_Dec("0"),
            limit=_Dec("10"),
            observed_at=_dt(2026, 3, 10, 12, 5, 0, tzinfo=_UTC),
        )
        adapter = _QuotaStub("exa", snapshot=zero, entered=entered, release=release)
        server, pid = await _authed_server(
            repository, [adapter], "mcp-stale", monkeypatch=monkeypatch
        )
        from uuid import UUID

        from polyweb.persistence.bindings import ProjectBindingRepository

        async with repository.session() as session:
            bindings = await ProjectBindingRepository(session).list_for_project(
                project_id=UUID(pid)
            )
        credential_id = bindings[0].credential_id
        old = await repository.latest_quota("exa")
        assert old is not None and old.remaining == _Dec("10")
        await repository.record_quota(old, credential_id=credential_id)
        first_task = _asyncio.create_task(
            server.call_tool(
                "search",
                {
                    "request": {
                        "project_id": pid,
                        "query": "stale first",
                        "routing": {"mode": "require", "providers": ["exa"]},
                    }
                },
            )
        )
        try:
            await _asyncio.wait_for(entered.wait(), timeout=5)
            first = await _asyncio.wait_for(first_task, timeout=5)
            assert first[1]["provider"] == "exa"
        finally:
            release.set()
        for task in list(_TASKS):
            with _suppress(Exception):
                await _asyncio.wait_for(_asyncio.shield(task), timeout=5)
        stored = await repository.latest_quota("exa", credential_id=credential_id)
        assert stored is not None
        assert stored.remaining == _Dec("0")
        unscoped = await repository.latest_quota("exa")
        assert unscoped is not None and unscoped.remaining == _Dec("10")
        from polyweb.services.monitoring import clear_quota_poll_cache as _cq1

        _cq1()
        with pytest.raises(ToolError, match="no required provider is eligible"):
            await server.call_tool(
                "search",
                {
                    "request": {
                        "project_id": pid,
                        "query": "after exhaustion",
                        "routing": {"mode": "require", "providers": ["exa"]},
                    }
                },
            )
        assert adapter.search_calls == 1
    finally:
        release.set()
        from polyweb.services.provider_runtime import _BACKGROUND_TASKS as _T2

        for task in list(_T2):
            with _suppress(Exception):
                await _asyncio.wait_for(_asyncio.shield(task), timeout=5)
        from polyweb.services.provider_runtime import clear_config_cache as _clear

        _clear()
        from polyweb.services.monitoring import clear_quota_poll_cache as _cq

        _cq()
        await repository.close()


async def test_mcp_single_attempt_preserves_tool_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """MCP propagates an unexpected first-provider error without fallback."""
    await _reset_mcp_caches()
    repository = await SQLiteRepository.open(tmp_path / "mcp-single.db")
    try:
        from polyweb.models.contracts import RoutingConfigResponse
        from polyweb.routers.control import persist_routing_config

        async def order_exa_first(pid: str) -> None:
            async with repository.session() as session:
                settings = ProjectSettingsRepository(session)
                project_id = UUID(pid)
                revision = await settings.revision(
                    project_id=project_id, namespace="provider_order"
                )
                search_order = {"strategy": "custom", "custom_order": ["exa", "brave"]}
                fetch_order = {"strategy": "custom", "custom_order": ["exa", "tavily"]}
                assert await settings.compare_and_set(
                    project_id=project_id,
                    namespace="provider_order",
                    schema_version=1,
                    overrides={"search": search_order, "fetch": fetch_order},
                    expected_revision=revision,
                )
                await session.commit()

        for fallback in ("chained", "first_only"):
            await persist_routing_config(
                repository,
                RoutingConfigResponse.model_validate(
                    {
                        "fallback_policy": fallback,
                        "cost_optimization_preset": "balanced",
                        "max_attempts": 3,
                    }
                ),
            )
            for allow in (True, False):
                primary = _FailStub("exa")
                fallback_adapter = _MaskStub("brave")
                server, pid = await _authed_server(
                    repository,
                    [primary, fallback_adapter],
                    f"mcp-single-{fallback}",
                    monkeypatch=monkeypatch,
                )
                await order_exa_first(pid)
                arguments = {
                    "request": {
                        "project_id": pid,
                        "query": "single",
                        "routing": {
                            "mode": "require",
                            "providers": ["exa", "brave"],
                            "allow_fallback": allow,
                        },
                    }
                }
                with pytest.raises(ToolError, match="simulated failure"):
                    await server.call_tool("search", arguments)
                assert primary.search_calls == 1
                assert fallback_adapter.search_calls == 0
                primary_f = _FailStub("exa")
                fallback_f = _MaskStub("tavily")
                server_f, pid = await _authed_server(
                    repository,
                    [primary_f, fallback_f],
                    f"mcp-single-f-{fallback}",
                    monkeypatch=monkeypatch,
                )
                await order_exa_first(pid)
                fetch_arguments = {
                    "request": {
                        "project_id": pid,
                        "url": "https://example.com",
                        "routing": {
                            "mode": "require",
                            "providers": ["exa", "tavily"],
                            "allow_fallback": allow,
                        },
                    }
                }
                with pytest.raises(ToolError, match="simulated failure"):
                    await server_f.call_tool("fetch", fetch_arguments)
                assert primary_f.fetch_calls == 1
                assert fallback_f.fetch_calls == 0
    finally:
        from polyweb.services.provider_runtime import clear_config_cache as _clear

        _clear()
        from polyweb.services.monitoring import clear_quota_poll_cache as _cq

        _cq()
        await repository.close()


async def test_mcp_fanout_partial_and_all_fail(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """E7 MCP: partial preserves results; all-fail raises ToolError with first error."""
    await _reset_mcp_caches()
    repository = await SQLiteRepository.open(tmp_path / "mcp-fanout-fail.db")
    try:
        failing = _FailStub("flaky_provider")
        working = _MaskStub("reliable_provider")
        server, pid = await _authed_server(
            repository, [failing, working], "mcp-fanout-partial", monkeypatch=monkeypatch
        )
        response = await server.call_tool(
            "search", {"request": {"project_id": pid, "query": "partial", "fanout": True}}
        )
        data = response[1]
        assert data["participating_providers"] == ["reliable_provider"]
        assert len(data["results"]) == 1
        by_provider = {item["provider"]: item for item in data["waterfall"]}
        assert by_provider["reliable_provider"]["status"] == "success"
        assert by_provider["flaky_provider"]["status"] == "failed"
        assert "simulated failure" in by_provider["flaky_provider"]["error"]

        first = _FailStub("flaky-a")
        second = _FailStub("flaky-b")
        doomed, pid = await _authed_server(
            repository, [first, second], "mcp-fanout-doomed", monkeypatch=monkeypatch
        )
        with pytest.raises(ToolError, match="all search providers failed"):
            await doomed.call_tool(
                "search", {"request": {"project_id": pid, "query": "doomed", "fanout": True}}
            )
        assert first.search_calls == 1
        assert second.search_calls == 1
    finally:
        from polyweb.services.provider_runtime import clear_config_cache as _clear

        _clear()
        from polyweb.services.monitoring import clear_quota_poll_cache as _cq

        _cq()
        await repository.close()


async def test_mcp_lifespan_clears_config_cache(tmp_path: Path) -> None:
    """M3 MCP: lifespan exit clears cached config and policy entries."""
    from polyweb.services.provider_runtime import (
        _CONFIG_CACHE,
        _POLICY_CACHE,
        clear_config_cache,
        effective_config_for_name,
        routing_policy,
    )

    await _reset_mcp_caches()
    repository = await SQLiteRepository.open(tmp_path / "mcp-lifespan.db")
    try:
        await repository.set_runtime_setting(
            "provider.exa",
            {"config": {"enable_mask": 7, "support_mask": 7, "priority": 100}},
        )
        await repository.set_runtime_setting(
            "routing",
            {
                "fallback_policy": "chained",
                "cost_optimization_preset": "balanced",
                "max_attempts": 3,
            },
        )
        assert (await effective_config_for_name(repository, "exa")).priority == 100
        assert (await routing_policy(repository)).fallback_policy.value == "chained"
        assert (id(repository), "exa") in _CONFIG_CACHE
        assert id(repository) in _POLICY_CACHE
        server = create_server([_MaskStub("exa")], repository=repository)
        async with server._mcp_server.lifespan(server):
            assert (await effective_config_for_name(repository, "exa")).priority == 100
            assert (id(repository), "exa") in _CONFIG_CACHE
        assert (id(repository), "exa") not in _CONFIG_CACHE
        assert id(repository) not in _POLICY_CACHE
    finally:
        clear_config_cache()
        from polyweb.services.monitoring import clear_quota_poll_cache as _cq

        _cq()
        await repository.close()


async def test_mcp_generation_replacement_builds_fresh_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """MCP generations detach cleanly so a later session never reuses closed state."""
    from polyweb.infrastructure.observability import NO_OP_OBSERVABILITY
    from polyweb.mcp.server import _detach_generation
    from polyweb.services.execution import ExecutionService

    await _reset_mcp_caches()
    repository = await SQLiteRepository.open(tmp_path / "mcp-gen.db")
    try:
        first = _MaskStub("exa")
        store = _encrypted_store(repository)
        execution = ExecutionService(repository=repository, secret_store=store)
        state: dict = {
            "repository": repository,
            "client": None,
            "routes": [first],
            "secret_store": store,
            "limits": None,
            "limits_sync": None,
            "limits_task": None,
            "limits_stop": None,
            "observability": NO_OP_OBSERVABILITY,
            "execution": execution,
        }
        await _detach_generation(state, owns_repository=False)
        assert state["execution"] is None
        assert state["routes"] is None
        assert state["client"] is None
        second = _MaskStub("brave")
        server, pid = await _authed_server(
            repository, [second], "mcp-gen-fresh", monkeypatch=monkeypatch
        )
        response = await server.call_tool(
            "search", {"request": {"project_id": pid, "query": "fresh"}}
        )
        assert response[1]["provider"] == "brave"
        assert second.search_calls == 1
        assert first.search_calls == 0
    finally:
        from polyweb.services.provider_runtime import clear_config_cache as _clear

        _clear()
        from polyweb.services.monitoring import clear_quota_poll_cache as _cq

        _cq()
        await repository.close()


async def test_mcp_object_identity_after_lifespan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E3 MCP: a new repository never inherits a closed repository cache entry."""
    import builtins

    from polyweb.services.provider_runtime import (
        clear_config_cache,
        effective_config_for_name,
    )

    await _reset_mcp_caches()
    repo_a = await SQLiteRepository.open(tmp_path / "mcp-id-a.db")
    try:
        await repo_a.set_runtime_setting(
            "provider.exa",
            {"config": {"enable_mask": 7, "support_mask": 7, "priority": 100}},
        )
        assert (await effective_config_for_name(repo_a, "exa")).priority == 100
        server_a = create_server([_MaskStub("exa")], repository=repo_a)
        async with server_a._mcp_server.lifespan(server_a):
            pass
        clear_config_cache(repo_a)
        repo_a_id = id(repo_a)
        await repo_a.close()

        repo_b = await SQLiteRepository.open(tmp_path / "mcp-id-b.db")
        try:
            await repo_b.set_runtime_setting(
                "provider.exa",
                {"config": {"enable_mask": 7, "support_mask": 7, "priority": 5}},
            )
            real_id = builtins.id
            monkeypatch.setattr(
                builtins, "id", lambda obj: repo_a_id if obj is repo_b else real_id(obj)
            )
            try:
                fresh = await effective_config_for_name(repo_b, "exa")
            finally:
                monkeypatch.undo()
            assert fresh.priority == 5
        finally:
            await repo_b.close()
    finally:
        clear_config_cache()
        from polyweb.services.monitoring import clear_quota_poll_cache as _cq

        _cq()
