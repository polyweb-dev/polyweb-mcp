"""Parallel-concurrency latency gate across multiple projects and providers.

Verifies that under realistic concurrent in-flight load (100 parallel requests
across two projects, multiple API keys, and multiple providers with simulated
upstream latency), Polyweb-added latency stays strictly under 30 ms at p95 with
100% HTTP 200 responses and zero leaked non-daemon threads on shutdown.
"""

from __future__ import annotations

import asyncio
import gc
import threading
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest

from polyweb.configuration.config import get_settings
from polyweb.infrastructure.encrypted_store import EncryptedDbSecretStore, load_secret_codec
from polyweb.models.contracts import SearchRequest, SearchResponse
from polyweb.persistence.storage import SQLiteRepository
from polyweb.routers.api import create_app
from polyweb.services.monitoring import clear_quota_poll_cache
from polyweb.services.provider_runtime import clear_config_cache
from tests.fixtures.api_keys import key_for_account
from tests.fixtures.execution import install_adapter_map, seed_execution_project
from tests.fixtures.latency import (
    OfflineAdapter,
    drain_background_tasks,
    percentile,
    search_payload,
    seed_latency_pools,
    seed_repository,
    warm_route_caches,
)
from tests.fixtures.latency_servers import lift_repository_rate_windows

_PROVIDERS = ("exa", "tavily", "parallel", "firecrawl")
_UPSTREAM_DELAY_SECONDS = 1.5
_LAUNCH_STAGGER_SECONDS = 0.012
_PARALLEL_REQUESTS = 100
_MIN_PEAK_IN_FLIGHT = 80
_ADDED_P95_BUDGET_MS = 30.0


class _DelayedOfflineAdapter(OfflineAdapter):
    """Offline adapter simulating realistic async upstream I/O delay."""

    def __init__(self, name: str, tracker: list[int], durations: dict[str, float]) -> None:
        super().__init__(name)
        self._tracker = tracker
        self._durations = durations

    async def search(self, request: SearchRequest) -> SearchResponse:
        self._tracker[0] += 1
        if self._tracker[0] > self._tracker[1]:
            self._tracker[1] = self._tracker[0]
        t0 = time.perf_counter()
        try:
            await asyncio.sleep(_UPSTREAM_DELAY_SECONDS)
            return await super().search(request)
        finally:
            self._durations[request.query] = (time.perf_counter() - t0) * 1000.0
            self._tracker[0] -= 1


async def test_parallel_multi_project_added_latency_under_30ms(
    tmp_path: Path, auth_secret: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    del auth_secret
    clear_config_cache()
    clear_quota_poll_cache()
    threads_before = {
        thread
        for thread in threading.enumerate()
        if thread.is_alive() and thread.name.startswith("polyweb-")
    }
    repository = await SQLiteRepository.open(tmp_path / "parallel-latency.db")
    in_flight_tracker = [0, 0]  # [current, peak]
    adapter_durations_ms: dict[str, float] = {}
    adapters = [
        _DelayedOfflineAdapter(name, in_flight_tracker, adapter_durations_ms) for name in _PROVIDERS
    ]
    try:
        await seed_repository(repository, list(_PROVIDERS))
        await lift_repository_rate_windows(repository, list(_PROVIDERS))
        store = EncryptedDbSecretStore(repository, load_secret_codec(get_settings()))
        project_a = await seed_execution_project(repository, name="Parallel Alpha")
        project_b = await seed_execution_project(repository, name="Parallel Beta")
        for proj in (project_a, project_b):
            proj_secrets: dict[str, str] = {}
            install_adapter_map(monkeypatch, adapters, secrets=proj_secrets)
            await seed_latency_pools(
                repository,
                project_id=proj.project_id,
                actor_id=proj.actor_id,
                store=store,
                providers=_PROVIDERS,
                secrets=proj_secrets,
            )
        key_a = await key_for_account(repository, project_a.actor_id, project_a.project_id)
        key_b = await key_for_account(repository, project_b.actor_id, project_b.project_id)

        app = create_app(adapters, repository=repository, secret_store=store)
        transport = httpx.ASGITransport(app=app)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=transport, base_url="http://test") as client,
        ):
            await warm_route_caches(repository, list(_PROVIDERS))

            async def _send(idx: int) -> tuple[int, float, str]:
                key = key_a if idx % 2 == 0 else key_b
                provider = _PROVIDERS[idx % len(_PROVIDERS)]
                query = f"parallel multi-project query {idx} {uuid4().hex[:8]}"
                payload: dict[str, Any] = search_payload(
                    "require", [provider], project_id=str(key.project_id)
                )
                payload["query"] = query
                t0 = time.perf_counter()
                resp = await client.post("/search", headers=key.headers(), json=payload)
                wall_ms = (time.perf_counter() - t0) * 1000.0
                return resp.status_code, wall_ms, query

            # Warm each (project, provider) adapter & authority lease once, then clear setup
            # garbage from migrations/earlier tests in the same pytest process before measuring.
            warm = await asyncio.gather(*(_send(i) for i in range(len(_PROVIDERS) * 2)))
            assert all(code == 200 for code, _, _ in warm)
            gc.collect()
            in_flight_tracker[1] = 0
            adapter_durations_ms.clear()

            # Launch 100 concurrent requests across both projects and all 4 providers,
            # sustaining 80+ simultaneous in-flight requests under 1.5s upstream latency.
            async def _paced(idx: int) -> tuple[int, float, str]:
                await asyncio.sleep(idx * _LAUNCH_STAGGER_SECONDS)
                return await _send(idx)

            outcomes = await asyncio.gather(*(_paced(i) for i in range(_PARALLEL_REQUESTS)))
            statuses = [code for code, _, _ in outcomes]
            assert statuses == [200] * _PARALLEL_REQUESTS
            assert in_flight_tracker[1] >= _MIN_PEAK_IN_FLIGHT, (
                f"expected at least {_MIN_PEAK_IN_FLIGHT} concurrent in-flight requests, "
                f"observed peak={in_flight_tracker[1]}"
            )

            added_samples = sorted(
                max(0.0, wall_ms - adapter_durations_ms[query]) for _, wall_ms, query in outcomes
            )
            added_p95 = percentile(added_samples, 95.0)
            assert added_p95 < _ADDED_P95_BUDGET_MS, (
                f"parallel added p95 {added_p95:.2f} ms exceeded {_ADDED_P95_BUDGET_MS:.0f} ms "
                f"(p50={percentile(added_samples, 50.0):.2f} ms, max={added_samples[-1]:.2f} ms)"
            )
    finally:
        await drain_background_tasks()
        clear_config_cache()
        clear_quota_poll_cache()
        await repository.close()

    leaked = {
        thread
        for thread in threading.enumerate()
        if thread.is_alive() and thread.name.startswith("polyweb-")
    } - threads_before
    assert leaked == set(), f"leaked polyweb worker threads: {leaked}"
