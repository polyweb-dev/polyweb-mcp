"""Unit tests for the per-credential adapter cache in services/execution.py."""

from __future__ import annotations

import asyncio
from typing import Any, cast
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import SecretStr

from polyweb.adapters.keenable import KeenableAdapter
from polyweb.infrastructure.resilience import ProviderOperationError
from polyweb.models.contracts import (
    SearchRequest,
    SearchResponse,
    SearchResult,
    UsageOperation,
)
from polyweb.models.observability import ActorType, ExecutionAttribution
from polyweb.models.provider_limits import AuthMode
from polyweb.services.execution import (
    CredentialAdapterCache,
    _escapes_fanout,
    _fanout_outcomes,
    _fanout_waterfall,
    _handled_outcome,
)
from polyweb.services.monitoring import tracked_call


class _Adapter:
    """The smallest adapter double the cache needs: a name and aclose."""

    name = "exa"

    def __init__(self) -> None:
        self.closed = False

    async def aclose(self) -> None:
        self.closed = True


def _key(generation: int = 1) -> Any:
    return ("exa", uuid4(), generation, 0, "config")


class _Preparation:
    """A prepare callable that waits for a gate, counting starts and finishes."""

    def __init__(self) -> None:
        self.gate = asyncio.Event()
        self.started = 0
        self.finished = 0

    async def __call__(self, adapter: Any) -> None:
        del adapter
        self.started += 1
        await self.gate.wait()
        self.finished += 1


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


async def test_concurrent_leases_share_one_preparation_and_survive_a_cancelled_waiter() -> None:
    """Review finding 7: one preparation serves every waiter; a cancelled waiter is isolated."""

    cache = CredentialAdapterCache()
    prepare = _Preparation()
    key = _key()
    adapters: list[_Adapter] = []

    def build() -> _Adapter:
        adapters.append(_Adapter())
        return adapters[-1]

    waiters = [asyncio.create_task(cache.lease(key, build, prepare)) for _ in range(3)]
    await _settle()
    waiters[0].cancel()
    await _settle()
    prepare.gate.set()
    leases = await asyncio.gather(waiters[1], waiters[2])

    with pytest.raises(asyncio.CancelledError):
        await waiters[0]
    assert (prepare.started, prepare.finished, len(adapters)) == (1, 1, 1)
    assert all(lease.adapter is adapters[0] for lease in leases)
    for lease in leases:
        lease.release()
    await cache.aclose()


async def test_dropping_an_entry_cancels_its_unfinished_preparation() -> None:
    """Review finding 5: a dropped entry's preparation cannot finish for a retired key."""

    cache = CredentialAdapterCache(max_entries=1)
    prepare = _Preparation()
    first = _Adapter()
    waiter = asyncio.create_task(cache.lease(_key(), lambda: first, prepare))
    await _settle()
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter

    other = await cache.lease(_key(), _Adapter)
    prepare.gate.set()
    await _settle()

    assert prepare.started == 1
    assert prepare.finished == 0, "a retired entry's preparation must not finish"
    assert first.closed is True
    other.release()
    await cache.aclose()


async def test_failed_preparation_is_retried_by_the_next_lease() -> None:
    """Review finding 3: a failed preparation is not cached as ready."""

    cache = CredentialAdapterCache()
    key = _key()
    calls = 0

    async def prepare(adapter: Any) -> None:
        nonlocal calls
        del adapter
        calls += 1
        if calls == 1:
            raise RuntimeError("database read failed")

    first = await cache.lease(key, _Adapter, prepare)
    first.release()
    second = await cache.lease(key, _Adapter, prepare)
    second.release()

    assert calls == 2
    assert first.adapter is not second.adapter
    await cache.aclose()


class _Terminal402SpyLimits:
    """Minimal limits stub recording whether ``record_terminal_402`` was invoked."""

    def __init__(self) -> None:
        self.terminal_402_calls: list[tuple[str, AuthMode]] = []

    def supports(self, provider: str, operation: object, auth_mode: AuthMode) -> bool:
        del provider, operation, auth_mode
        return False

    async def record_terminal_402(
        self,
        provider: str,
        auth_mode: AuthMode,
        *,
        credential_id: UUID | None = None,
        upstream_pool_id: UUID | None = None,
    ) -> None:
        del credential_id, upstream_pool_id
        self.terminal_402_calls.append((provider, auth_mode))


async def test_keyless_keenable_402_stays_per_leg_in_fanout_while_keyed_402_escapes() -> None:
    """POLYWEBMCP-48 / AC #3: keyless Keenable 402 fails only its leg; keyed 402 aborts fanout."""

    project_id = UUID("00000000-0000-4000-8000-0000000000aa")
    attribution = ExecutionAttribution(
        project_id=project_id,
        actor_type=ActorType.HUMAN,
        actor_id=UUID("00000000-0000-4000-8000-0000000000bb"),
    )
    request = SearchRequest(project_id=str(project_id), query="keenable 402 fanout", limit=2)
    sibling_response = SearchResponse(
        query=request.query,
        provider="exa",
        results=[SearchResult(title="sibling", url=cast(Any, "https://example.com/sibling"))],
        total_results=1,
    )

    async def run_keenable_leg(
        adapter: KeenableAdapter, limits: _Terminal402SpyLimits
    ) -> tuple[str, SearchResponse | None, int, str, int, str | None]:
        try:
            response = await tracked_call(
                None,
                adapter,
                lambda target: target.search(request),
                operation=UsageOperation.SEARCH,
                attribution=attribution,
                request=request,
                limits=cast(Any, limits),
            )
        except Exception as exc:
            if _escapes_fanout(exc):
                raise
            return _handled_outcome(adapter.name, exc, 1)
        return (adapter.name, response, 1, "success", len(response.results), None)

    keyless_client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(402, json={"error": "HTTP 402"}))
    )
    keyed_client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(402, json={"error": "HTTP 402"}))
    )
    keyless_limits = _Terminal402SpyLimits()
    keyed_limits = _Terminal402SpyLimits()
    try:
        keyless_adapter = KeenableAdapter(keyless_client, api_key=None)
        keyed_adapter = KeenableAdapter(keyed_client, api_key=SecretStr("keenable-test-secret"))

        async def healthy_sibling() -> tuple[str, SearchResponse | None, int, str, int, str | None]:
            return ("exa", sibling_response, 2, "success", 1, None)

        outcomes = await _fanout_outcomes(
            [
                asyncio.ensure_future(run_keenable_leg(keyless_adapter, keyless_limits)),
                asyncio.ensure_future(healthy_sibling()),
            ]
        )
        waterfall, successful, errors = _fanout_waterfall(outcomes)

        assert [provider for provider, _ in successful] == ["exa"]
        assert len(successful[0][1].results) == 1
        assert [(item.provider, item.status) for item in waterfall] == [
            ("keenable", "failed"),
            ("exa", "success"),
        ]
        assert len(errors) == 1
        assert keyless_limits.terminal_402_calls == []

        async def held_sibling() -> tuple[str, SearchResponse | None, int, str, int, str | None]:
            await asyncio.sleep(30)
            return ("exa", sibling_response, 2, "success", 1, None)

        held_task = asyncio.ensure_future(held_sibling())
        keyed_task = asyncio.ensure_future(run_keenable_leg(keyed_adapter, keyed_limits))
        with pytest.raises(ProviderOperationError) as keyed_exc:
            await _fanout_outcomes([held_task, keyed_task])
        assert keyed_exc.value.error.code == "quota_exhausted"
        assert keyed_exc.value.error.status_code == 402
        assert held_task.cancelled()
        assert keyed_limits.terminal_402_calls == [("keenable", AuthMode.KEYED)]
    finally:
        await keyless_client.aclose()
        await keyed_client.aclose()
