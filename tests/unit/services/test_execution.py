"""Unit tests for the per-credential adapter cache in services/execution.py."""

from __future__ import annotations

import asyncio
import logging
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
from polyweb.services.credentials import ResolvedCredential
from polyweb.services.execution import (
    CredentialAdapterCache,
    ExecutionService,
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


class _Clock:
    """Deterministic monotonic clock for backoff tests."""

    def __init__(self, start: float = 0.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


async def test_repeated_preparation_failures_back_off_with_one_warning_per_attempt(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """POLYWEBMCP-26: repeated failures space retries with bounded backoff and 1 warning/attempt."""

    clock = _Clock()
    adapters: list[_Adapter] = []
    calls = 0
    should_fail = True

    def fake_factory(_provider: str) -> Any:
        def build(_client: Any, api_key: Any = None) -> _Adapter:
            del api_key
            adapter = _Adapter()
            adapters.append(adapter)
            return adapter

        return build

    async def fake_pool(_credential_id: Any) -> Any:
        return None

    async def prepare(*_args: Any, **_kwargs: Any) -> None:
        nonlocal calls
        calls += 1
        if should_fail:
            raise RuntimeError("database read failed")

    monkeypatch.setattr("polyweb.services.execution.adapter_factory", fake_factory)
    monkeypatch.setattr("polyweb.services.execution.prepare_adapter_quota", prepare)

    service = object.__new__(ExecutionService)
    service._closed = False
    service._client = object()
    service._limits = None
    service._repository = object()
    service._adapter_cache = CredentialAdapterCache(
        prepare_backoff_base=1.0,
        prepare_backoff_max=4.0,
        clock=clock,
    )
    monkeypatch.setattr(service, "_observation_upstream_pool", fake_pool)

    credential = ResolvedCredential(
        credential_id=uuid4(),
        provider_type="exa",
        generation=1,
        permitted_operations=frozenset(),
        secret=SecretStr("exa-test-key"),
    )

    async def lease_once() -> Any:
        lease = await service._lease_adapter(credential)
        adapter = lease.adapter
        lease.release()
        return adapter

    def warning_count() -> int:
        return sum(
            1
            for record in caplog.records
            if record.name == "polyweb.services.execution"
            and "adapter quota state could not be restored" in record.getMessage()
        )

    caplog.set_level(logging.WARNING, logger="polyweb.services.execution")

    # 1st failure retries immediately on the next lease; 2nd starts 1s backoff.
    first = await lease_once()
    second = await lease_once()
    assert first is not second
    assert (calls, len(adapters), warning_count()) == (2, 2, 2)

    # Requests inside the 1s backoff window proceed using the cached unprepared adapter.
    for delta in (0.0, 0.5, 0.49):
        clock.advance(delta)
        assert await lease_once() is second
    assert (calls, len(adapters), warning_count()) == (2, 2, 2)

    # Exponential backoff steps: 1s -> 2s -> 4s -> 4s (capped at prepare_backoff_max).
    current = second
    for expected_calls, expected_delay in ((3, 2.0), (4, 4.0), (5, 4.0)):
        clock.advance(0.02)
        rebuilt = await lease_once()
        assert rebuilt is not current
        current = rebuilt
        assert (calls, len(adapters), warning_count()) == (
            expected_calls,
            expected_calls,
            expected_calls,
        )
        clock.advance(expected_delay - 0.01)
        assert await lease_once() is current
        assert (calls, warning_count()) == (expected_calls, expected_calls)

    # Recovery succeeds once the capped backoff expires and resets backoff state.
    should_fail = False
    clock.advance(0.02)
    healthy = await lease_once()
    assert healthy is not current
    assert (calls, len(adapters), warning_count()) == (6, 6, 5)

    clock.advance(100.0)
    assert await lease_once() is healthy
    assert (calls, warning_count()) == (6, 5)

    # After retiring and failing twice again, backoff restarts at 1s (not 4s).
    should_fail = True
    service.retire_credential_adapters({credential.credential_id})
    await lease_once()
    backed_off = await lease_once()
    assert (calls, warning_count()) == (8, 7)
    clock.advance(0.99)
    assert await lease_once() is backed_off
    clock.advance(0.02)
    retried = await lease_once()
    assert retried is not backed_off
    assert (calls, warning_count()) == (9, 8)
    await service._adapter_cache.aclose()


async def test_preparation_backoff_coalesces_concurrent_retries_and_resets_on_invalidation() -> (
    None
):
    """Concurrent waiters share one retry, credentials stay isolated, and retire/LRU bound state."""

    clock = _Clock()
    cache = CredentialAdapterCache(
        max_entries=2,
        prepare_backoff_base=1.0,
        prepare_backoff_max=8.0,
        clock=clock,
    )
    cred_a = uuid4()
    key_a = ("exa", cred_a, 1, 0, "cfg-a")
    key_b = ("exa", uuid4(), 1, 0, "cfg-b")

    gate = asyncio.Event()
    gate.set()
    calls_a = 0
    calls_b = 0

    async def fail_a(_adapter: Any) -> None:
        nonlocal calls_a
        calls_a += 1
        await gate.wait()
        raise RuntimeError("broken repo")

    async def ok_b(_adapter: Any) -> None:
        nonlocal calls_b
        calls_b += 1

    # Two failures put key_a into 1s backoff; key_b is unaffected.
    for _ in range(2):
        lease = await cache.lease(key_a, _Adapter, fail_a)
        lease.release()
    lease_b = await cache.lease(key_b, _Adapter, ok_b)
    lease_b.release()
    assert (calls_a, calls_b) == (2, 1)

    # At backoff expiry, 4 concurrent waiters coalesce onto one retry and count as one failure.
    clock.advance(1.0)
    gate.clear()
    waiters = [asyncio.create_task(cache.lease(key_a, _Adapter, fail_a)) for _ in range(4)]
    await _settle()
    gate.set()
    leases = await asyncio.gather(*waiters)
    for lease in leases:
        lease.release()
    assert calls_a == 3
    assert len({lease.adapter for lease in leases}) == 1

    # Single failure increment means next backoff is 2s (not 8s).
    clock.advance(1.99)
    still_cached = await cache.lease(key_a, _Adapter, fail_a)
    still_cached.release()
    assert calls_a == 3
    clock.advance(0.02)
    retried = await cache.lease(key_a, _Adapter, fail_a)
    retried.release()
    assert calls_a == 4

    # Explicit credential retirement clears the backoff window immediately.
    cache.retire_credentials({cred_a})
    rebuilt = await cache.lease(key_a, _Adapter, fail_a)
    rebuilt.release()
    assert calls_a == 5

    # Rotating generation/token/config clears older failure entries and keeps state bounded.
    newer_gen = ("exa", cred_a, 2, 0, "cfg-a")
    cache.retire_other_generations(cred_a, 2, keep=newer_gen)
    assert key_a not in cache._prepare_failures
    lease = await cache.lease(newer_gen, _Adapter, fail_a)
    lease.release()
    newer_cfg = ("exa", cred_a, 2, 0, "cfg-b")
    cache.retire_other_configs("exa", cred_a, 2, keep=newer_cfg)
    assert newer_gen not in cache._prepare_failures
    lease = await cache.lease(newer_cfg, _Adapter, fail_a)
    lease.release()
    newer_tok = ("exa", cred_a, 2, 1, "cfg-b")
    cache.retire_other_tokens(cred_a, 1, keep=newer_tok)
    assert newer_cfg not in cache._prepare_failures
    for _ in range(5):
        ephemeral = _key()
        lease = await cache.lease(ephemeral, _Adapter, fail_a)
        lease.release()
    assert len(cache._prepare_failures) <= 2
    await cache.aclose()


async def test_adapter_cache_on_evict_fires_only_when_no_live_entry_remains() -> None:
    """on_evict runs on retire/LRU/aclose, never while a rotated live entry remains."""

    evicted: list[tuple[str, UUID]] = []
    cache = CredentialAdapterCache(max_entries=2, on_evict=lambda p, cid: evicted.append((p, cid)))
    cred_a, cred_b, cred_c = uuid4(), uuid4(), uuid4()
    gen1 = ("keenable", cred_a, 1, 0, "cfg-1")
    gen2 = ("keenable", cred_a, 2, 0, "cfg-1")
    cfg2 = ("keenable", cred_a, 2, 0, "cfg-2")
    key_b = ("keenable", cred_b, 1, 0, "cfg-1")
    key_c = ("keenable", cred_c, 1, 0, "cfg-1")

    l1 = await cache.lease(gen1, _Adapter)
    l2 = await cache.lease(gen2, _Adapter)
    cache.retire_other_generations(cred_a, 2, keep=gen2)
    l1.release()
    assert evicted == []

    l_cfg2 = await cache.lease(cfg2, _Adapter)
    cache.retire_other_configs("keenable", cred_a, 2, keep=cfg2)
    l2.release()
    assert evicted == []

    l_cfg2.release()
    cache.retire_credentials({cred_a})
    assert evicted == [("keenable", cred_a)]

    # LRU eviction triggers on_evict for the dropped idle credential.
    (await cache.lease(key_b, _Adapter)).release()
    (await cache.lease(key_c, _Adapter)).release()
    (await cache.lease(gen2, _Adapter)).release()
    assert evicted == [("keenable", cred_a), ("keenable", cred_b)]

    # aclose notifies remaining cached entries exactly once.
    await cache.aclose()
    assert set(evicted[2:]) == {("keenable", cred_c), ("keenable", cred_a)}
    await cache.aclose()
    assert len(evicted) == 4


def test_leg_quota_blocked_unblocks_tinyfish_at_utc_midnight() -> None:
    """Tinyfish's daily free-allowance zero blocks before 00:00 UTC and clears at 00:00 UTC."""
    from datetime import UTC, datetime
    from decimal import Decimal
    from types import SimpleNamespace

    from polyweb.models.contracts import QuotaSnapshot, QuotaSource
    from polyweb.services.execution import ExecutionService

    binding_id = uuid4()
    leg = cast(Any, SimpleNamespace(binding_id=binding_id, provider="tinyfish"))
    reset_at = datetime(2026, 11, 18, 0, 0, 0, tzinfo=UTC)
    quota = QuotaSnapshot(
        provider="tinyfish",
        source=QuotaSource.OBSERVED,
        remaining=Decimal("0"),
        limit=Decimal("12000"),
        reset_at=reset_at,
        observed_at=datetime(2026, 11, 17, 14, 30, tzinfo=UTC),
        metadata={
            "exhaustion": True,
            "exhaustion_status": 429,
            "reason": "free_allowance_exhausted",
        },
    )
    quotas = {binding_id: quota}

    assert (
        ExecutionService._leg_quota_blocked(
            leg, quotas, now=datetime(2026, 11, 17, 23, 59, 59, tzinfo=UTC)
        )
        is True
    )
    assert ExecutionService._leg_quota_blocked(leg, quotas, now=reset_at) is False
    assert (
        ExecutionService._leg_quota_blocked(
            leg, quotas, now=datetime(2026, 11, 18, 0, 0, 1, tzinfo=UTC)
        )
        is False
    )

    # Non-resetting hard zeros remain blocked past the same timestamp.
    other_leg = cast(Any, SimpleNamespace(binding_id=binding_id, provider="brave"))
    other_quota = quota.model_copy(update={"provider": "brave"})
    assert ExecutionService._leg_quota_blocked(other_leg, {binding_id: other_quota}, now=reset_at)


def test_fanout_waterfall_and_aggregate_usage_edge_cases() -> None:
    """Waterfall rows and aggregate usage handle free, unknown, and single-survivor legs."""
    from datetime import UTC, datetime
    from decimal import Decimal

    from polyweb.models.contracts import CostSource, UnitKind, UsageEvent
    from polyweb.services.execution_legs import (
        _aggregate_fanout_usage,
        _failed_fanout_outcome,
        _succeeded_fanout_outcome,
    )

    now = datetime(2026, 12, 14, 0, 0, tzinfo=UTC)
    req = SearchRequest(project_id="00000000-0000-4000-8000-0000000000aa", query="q", limit=5)

    def _ok(
        provider: str,
        elapsed: int,
        send: int,
        *,
        usage: UsageEvent | None = None,
        gap: dict[str, Any] | None = None,
    ) -> Any:
        hit = SearchResult(title=provider, url=cast(Any, f"https://example.com/{provider}"))
        resp = SearchResponse(
            query="q", provider=provider, results=[hit], total_results=1, usage=usage, usage_gap=gap
        )
        return _succeeded_fanout_outcome(
            provider, resp, elapsed, provider_latency_ms=send, auth_mode=AuthMode.KEYED, request=req
        )

    def _ev(provider: str, units: str, kind: UnitKind, **meta: Any) -> UsageEvent:
        return UsageEvent(
            provider=provider,
            operation=UsageOperation.SEARCH,
            units=Decimal(units),
            unit_kind=kind,
            observed_at=now,
            metadata=meta,
        )

    keen = _ok("keenable", 140, 40, usage=_ev("keenable", "1", UnitKind.CREDIT, paid=False))
    tiny = _ok("tinyfish", 35, 30, usage=_ev("tinyfish", "1", UnitKind.REQUEST, cost_usd=0))
    you = _ok("you", 50, 48, gap={"units": Decimal("0.005"), "currency": "USD", "estimated": True})
    unknown = _ok("mystery", 25, 25)
    failed = _failed_fanout_outcome("broken", RuntimeError("boom"), 15, provider_latency_ms=None)

    wf_free, _, _ = _fanout_waterfall([keen, tiny])
    assert (wf_free[0].cost_credits, wf_free[0].cost_usd, wf_free[0].cost_source) == (
        0.0,
        Decimal("0"),
        CostSource.REPORTED,
    )
    assert wf_free[1].cost_credits == 0.0
    agg_free = _aggregate_fanout_usage(
        wf_free,
        participating=["keenable", "tinyfish"],
        fused_count=2,
        total_elapsed_ms=140,
        observed_at=now,
    )
    assert agg_free is not None and agg_free.unit_kind is UnitKind.FREE and agg_free.units == 0
    assert agg_free.metadata["cost_complete"] is True

    wf_unk, _, _ = _fanout_waterfall([tiny, unknown])
    assert wf_unk[1].cost_credits is None and wf_unk[1].cost_usd is None
    assert (
        _aggregate_fanout_usage(
            wf_unk,
            participating=["tinyfish", "mystery"],
            fused_count=2,
            total_elapsed_ms=40,
            observed_at=now,
        )
        is None
    )

    wf_one, _, _ = _fanout_waterfall([failed, you])
    assert wf_one[0].provider_latency_ms is None and wf_one[0].cost_credits is None
    assert wf_one[1].cost_usd == Decimal("0.005")
    agg_one = _aggregate_fanout_usage(
        wf_one, participating=["you"], fused_count=1, total_elapsed_ms=50, observed_at=now
    )
    assert agg_one is not None and (agg_one.provider, agg_one.units, agg_one.latency_ms) == (
        "you",
        Decimal("0.005"),
        48,
    )


async def test_observed_402_denial_surfaces_402_in_require_and_waterfall_in_fanout() -> None:
    """Observed 402 yields local 402 in require/single, skips in auto, and logs in fanout."""
    from datetime import UTC, datetime
    from decimal import Decimal
    from types import SimpleNamespace

    from polyweb.configuration.provider_config import ProviderConfig
    from polyweb.models.contracts import (
        HealthStatus,
        ProviderHealth,
        QuotaSnapshot,
        QuotaSource,
        RoutingConfigResponse,
        RoutingMode,
        RoutingPreference,
    )
    from polyweb.models.credentials import CredentialOperation
    from polyweb.models.execution_failures import ExecutionBindingMissing
    from polyweb.models.projects import CredentialOwnerScope
    from polyweb.models.provider_limits import LimitDeniedError
    from polyweb.persistence.bindings import StoredBinding
    from polyweb.services.execution_legs import (
        ExecutionPlan,
        _Candidate,
        _FanoutLegOutcome,
        _Leg,
        _LegChain,
        _local_402_denial,
        _partition_plan_legs,
        _prepare_fanout_fast,
        verify_pre_admission_usability,
    )

    now = datetime(2026, 12, 14, 0, 0, tzinfo=UTC)
    pid = uuid4()

    def _cand(provider: str) -> _Candidate:
        bid, cid = uuid4(), uuid4()
        binding = StoredBinding(
            bid,
            pid,
            cid,
            CredentialOwnerScope.PROJECT,
            provider,
            frozenset({CredentialOperation.SEARCH}),
            1,
            {},
            uuid4(),
            now,
            now,
            1,
        )
        return _Candidate(binding, provider, cid, 1, ProviderConfig(), None)

    c_tav, c_brv = _cand("tavily"), _cand("brave")

    class _Resolver:
        def __init__(self, *, tav_402: bool, tav_other_block: bool = False) -> None:
            self.tav_402 = tav_402
            self.tav_other_block = tav_other_block

        async def resolve_candidate_leg(
            self,
            context: Any,
            candidate: _Candidate,
            operation: CredentialOperation,
            *,
            project_max_concurrency: int | None,
        ) -> _Leg:
            del context, operation, project_max_concurrency
            lease = SimpleNamespace(release=lambda: None, adapter=None)
            return cast(
                _Leg,
                SimpleNamespace(
                    binding=candidate.binding,
                    binding_id=candidate.binding.id,
                    provider=candidate.provider,
                    lease=lease,
                ),
            )

        async def _resolve_leg(
            self,
            context: Any,
            binding: StoredBinding,
            operation: CredentialOperation,
            *,
            project_max_concurrency: int | None,
            expected_generation: int,
            prefetched_leg: Any = None,
        ) -> _Leg:
            del expected_generation, prefetched_leg
            cand = c_tav if binding.id == c_tav.binding.id else c_brv
            return await self.resolve_candidate_leg(
                context, cand, operation, project_max_concurrency=project_max_concurrency
            )

        def leg_allows(self, leg: Any, request: Any, operation: Any) -> bool:
            del leg, request, operation
            return True

        _leg_allows = leg_allows

        async def _candidate_block_outcome(
            self,
            leg: _Leg,
            health: ProviderHealth | None,
            operation: UsageOperation | None = None,
        ) -> tuple[bool, LimitDeniedError | None]:
            del health
            if leg.provider == "tavily":
                if self.tav_402:
                    return True, _local_402_denial("tavily", operation)
                if self.tav_other_block:
                    return True, None
            return False, None

        async def candidate_blocked(self, leg: _Leg, health: ProviderHealth | None) -> bool:
            blocked, _ = await self._candidate_block_outcome(leg, health)
            return blocked

        _candidate_blocked = candidate_blocked

    ctx = cast(Any, SimpleNamespace(project_id=pid))
    req_req = SearchRequest(
        project_id=pid,
        query="q",
        routing=RoutingPreference(mode=RoutingMode.REQUIRE, providers=["tavily"]),
    )
    req_auto = SearchRequest(project_id=pid, query="q")
    req_fan = SearchRequest(
        project_id=pid,
        query="q",
        routing=RoutingPreference(mode=RoutingMode.FANOUT, providers=["tavily", "brave"]),
    )

    resolver_402 = _Resolver(tav_402=True)
    # REQUIRE with only observed-402 leg -> local 402 LimitDeniedError (cached + uncached paths).
    plan_req = ExecutionPlan(RoutingConfigResponse(), ctx, 4, (c_tav,))
    with pytest.raises(LimitDeniedError) as exc_req:
        await verify_pre_admission_usability(
            resolver_402, plan_req, req_req, UsageOperation.SEARCH, is_fanout=False
        )
    assert exc_req.value.status_code == 402 and exc_req.value.error.code == "budget_exhausted"

    chain = _LegChain(resolver_402, (c_tav,), req_req, UsageOperation.SEARCH, ctx, 4, {}, {})
    assert await chain.next() is None
    err = chain.missing_error()
    assert isinstance(err, LimitDeniedError) and err.status_code == 402

    # AUTO skips observed-402 leg and picks healthy sibling.
    plan_auto = ExecutionPlan(RoutingConfigResponse(), ctx, 4, (c_tav, c_brv))
    assert (
        await verify_pre_admission_usability(
            resolver_402, plan_auto, req_auto, UsageOperation.SEARCH, is_fanout=False
        )
        == "auto:brave,tavily"
    )
    chain_auto = _LegChain(
        resolver_402,
        (c_tav, c_brv),
        req_auto,
        UsageOperation.SEARCH,
        ctx,
        4,
        plan_auto.verified_blocked,
        plan_auto.verified_denials,
    )
    selected = await chain_auto.next()
    assert selected is not None and selected.provider == "brave"

    # FANOUT keeps observed-402 leg as failed waterfall outcome alongside healthy sibling.
    plan_fan = ExecutionPlan(RoutingConfigResponse(), ctx, 4, (c_tav, c_brv))
    assert (
        await verify_pre_admission_usability(
            resolver_402, plan_fan, req_fan, UsageOperation.SEARCH, is_fanout=True
        )
        == "fanout:brave"
    )
    _, items = await _prepare_fanout_fast(resolver_402, req_fan, plan_fan)
    assert len(items) == 2
    assert isinstance(items[0], _FanoutLegOutcome) and items[0].provider == "tavily"
    assert "budget_exhausted" in (items[0].error or "")
    assert getattr(items[1], "provider", None) == "brave"

    # Non-402 block still raises ExecutionBindingMissing (503).
    resolver_503 = _Resolver(tav_402=False, tav_other_block=True)
    with pytest.raises(ExecutionBindingMissing, match="no required provider is eligible: tavily"):
        await verify_pre_admission_usability(
            resolver_503,
            ExecutionPlan(RoutingConfigResponse(), ctx, 4, (c_tav,)),
            req_req,
            UsageOperation.SEARCH,
            is_fanout=False,
        )

    # Slow-path partition matches: observed-402 raises LimitDeniedError, UNAVAILABLE keeps 503.
    tav_leg = cast(_Leg, SimpleNamespace(binding_id=c_tav.binding.id, provider="tavily"))
    tav_402_q = QuotaSnapshot(
        provider="tavily",
        source=QuotaSource.OBSERVED,
        remaining=Decimal("0"),
        limit=Decimal("1000"),
        observed_at=now,
        metadata={"exhaustion": True, "exhaustion_status": 402, "vendor_402": True},
    )
    with pytest.raises(LimitDeniedError) as slow_exc:
        _partition_plan_legs(
            [tav_leg],
            {},
            {tav_leg.binding_id: tav_402_q},
            UsageOperation.SEARCH,
            req_req.routing,
            is_blocked=lambda *_: True,
        )
    assert slow_exc.value.status_code == 402
    with pytest.raises(ExecutionBindingMissing):
        _partition_plan_legs(
            [tav_leg],
            {
                tav_leg.binding_id: ProviderHealth(
                    provider="tavily", status=HealthStatus.UNAVAILABLE, checked_at=now
                )
            },
            {tav_leg.binding_id: tav_402_q},
            UsageOperation.SEARCH,
            req_req.routing,
            is_blocked=lambda *_: True,
        )
