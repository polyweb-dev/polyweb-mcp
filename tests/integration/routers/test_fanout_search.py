"""Fanout search integration tests: concurrent dispatch and RRF fusion over HTTP.

Drives the real FastAPI app with stub adapters via the TestClient so no
provider keys or HTTP calls are needed. A real SQLite repository proves
telemetry is recorded for every participating provider.
"""

import re
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import AnyHttpUrl

from polyweb.adapters.base import ProviderAdapter
from polyweb.infrastructure.resilience import ProviderOperationError, ResilientRunner
from polyweb.models.contracts import (
    CostEstimate,
    FetchRequest,
    FetchResponse,
    HealthStatus,
    ProviderCapabilities,
    ProviderHealth,
    QuotaSnapshot,
    SearchRequest,
    SearchResponse,
    SearchResult,
    UsageEvent,
    UsageOperation,
)
from polyweb.persistence.storage import SQLiteRepository
from polyweb.routers.api import create_app
from tests.fixtures.auth import (
    account_id_from_pair,
    raw_auth_headers,
    register_and_login,
    temp_email,
)
from tests.fixtures.execution import allow_full_trace_capture, seed_app_bound_project
from tests.fixtures.usage_ledger import all_usage_events


@pytest.fixture
async def repository(tmp_path: Path) -> AsyncIterator[SQLiteRepository]:
    db_path = tmp_path / "telemetry.db"
    repo = await SQLiteRepository.open(db_path)
    yield repo
    await repo.close()


class FakeSearchAdapter(ProviderAdapter):
    """Test adapter that returns configurable search results and tracks call count."""

    def __init__(
        self,
        name: str,
        results: list[SearchResult] | None = None,
        *,
        fail: bool = False,
    ) -> None:
        self._name = name
        self._results = results or []
        self.fail = fail
        self.search_calls = 0

    @property
    def name(self) -> str:
        return self._name

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(search=True, fetch=False, cost_estimate=False)

    async def search(self, request: SearchRequest) -> SearchResponse:
        self.search_calls += 1
        if self.fail:
            raise RuntimeError(f"Provider {self.name} simulated failure")
        return SearchResponse(
            query=request.query,
            provider=self.name,
            results=self._results,
            total_results=len(self._results),
            usage=UsageEvent(
                provider=self.name,
                operation=UsageOperation.SEARCH,
                units=Decimal("1"),
                observed_at=datetime.now(UTC),
            ),
        )

    async def fetch(self, request: FetchRequest) -> FetchResponse:
        raise NotImplementedError

    async def estimate_cost(self, request: SearchRequest | FetchRequest) -> CostEstimate:
        return CostEstimate(provider=self.name, operation=UsageOperation.SEARCH, units=Decimal("0"))

    async def quota(self) -> QuotaSnapshot | None:
        return None

    async def health(self) -> ProviderHealth:
        return ProviderHealth(
            provider=self.name,
            status=HealthStatus.HEALTHY,
            checked_at=datetime.now(UTC),
        )


async def test_fanout_search_runs_all_providers_in_parallel_and_fuses_results(
    monkeypatch: pytest.MonkeyPatch,
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    # Use one Agent account for the search.
    # Provider 1 (Exa) returns exclusive hit at rank 1, and shared hit at rank 2
    exa_results = [
        SearchResult(
            title="Exa Unique Page",
            url=AnyHttpUrl("https://example.com/exa-exclusive"),
            snippet="Snippet exclusively from Exa",
        ),
        SearchResult(
            title="Consensus Hit",
            url=AnyHttpUrl("https://example.com/consensus-page?utm_source=exa"),
            snippet="Snippet from Exa about consensus page",
        ),
    ]
    exa_adapter = FakeSearchAdapter("exa", exa_results)

    # Provider 2 (Brave) returns exclusive hit at rank 1, and shared hit at rank 2
    brave_results = [
        SearchResult(
            title="Brave Unique Page",
            url=AnyHttpUrl("https://example.com/brave-exclusive"),
            snippet="Snippet exclusively from Brave",
        ),
        SearchResult(
            title="Consensus Hit - Full Title",
            url=AnyHttpUrl("https://www.example.com/consensus-page/"),
            snippet="Longer, richer snippet from Brave about consensus page",
        ),
    ]
    brave_adapter = FakeSearchAdapter("brave", brave_results)

    app = create_app([exa_adapter, brave_adapter], repository=repository)

    with TestClient(app) as client:
        pair = register_and_login(client, temp_email("fanout-fuse"))
        headers = raw_auth_headers(pair["access_token"])
        pid = str(
            (
                await seed_app_bound_project(
                    repository,
                    user_id=account_id_from_pair(pair),
                    app=app,
                    monkeypatch=monkeypatch,
                )
            ).project_id
        )
        # Fanout search with fanout=True
        response = client.post(
            "/search",
            json={"project_id": pid, "query": "test query", "fanout": True, "limit": 10},
            headers=headers,
        )

    assert response.status_code == 200
    data = response.json()

    assert data["provider"] == "aggregated"
    assert set(data["participating_providers"]) == {"exa", "brave"}
    assert exa_adapter.search_calls == 1
    assert brave_adapter.search_calls == 1

    # Consensus result should be ranked #1 by RRF
    results = data["results"]
    assert len(results) == 3
    first = results[0]
    assert "consensus-page" in first["url"]
    assert set(first["metadata"]["sources"]) == {"exa", "brave"}
    assert first["metadata"]["source_ranks"] == {"exa": 2, "brave": 2}
    assert first["title"] == "Consensus Hit - Full Title"
    assert first["snippet"] == "Longer, richer snippet from Brave about consensus page"

    # Verify telemetry was recorded for both providers in repository
    events = await all_usage_events(repository)
    provider_names = {e.provider for e in events}
    assert "exa" in provider_names
    assert "brave" in provider_names


async def test_fanout_search_via_routing_mode_fanout(
    monkeypatch: pytest.MonkeyPatch,
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    # Use one Agent account for the search.
    p1 = FakeSearchAdapter(
        "p1",
        [SearchResult(title="P1 Hit", url=AnyHttpUrl("https://example.com/p1"), snippet="P1")],
    )
    p2 = FakeSearchAdapter(
        "p2",
        [SearchResult(title="P2 Hit", url=AnyHttpUrl("https://example.com/p2"), snippet="P2")],
    )
    app = create_app([p1, p2], repository=repository)

    with TestClient(app) as client:
        pair = register_and_login(client, temp_email("fanout-mode"))
        headers = raw_auth_headers(pair["access_token"])
        pid = str(
            (
                await seed_app_bound_project(
                    repository,
                    user_id=account_id_from_pair(pair),
                    app=app,
                    monkeypatch=monkeypatch,
                )
            ).project_id
        )
        response = client.post(
            "/search",
            json={"project_id": pid, "query": "query", "routing": {"mode": "fanout"}},
            headers=headers,
        )

    assert response.status_code == 200
    data = response.json()
    assert data["provider"] == "aggregated"
    assert set(data["participating_providers"]) == {"p1", "p2"}
    assert p1.search_calls == 1
    assert p2.search_calls == 1
    assert len(data["results"]) == 2


async def test_fanout_search_tolerates_individual_provider_failure(
    monkeypatch: pytest.MonkeyPatch,
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    """AC: When one provider raises an error, other results are still fused and returned."""
    # Use one Agent account for the search.
    failing_adapter = FakeSearchAdapter("flaky_provider", fail=True)
    working_adapter = FakeSearchAdapter(
        "reliable_provider",
        [
            SearchResult(
                title="Reliable Hit",
                url=AnyHttpUrl("https://example.com/reliable"),
                snippet="Reliable content",
            )
        ],
    )
    app = create_app([failing_adapter, working_adapter], repository=repository)

    with TestClient(app) as client:
        pair = register_and_login(client, temp_email("fanout-tolerate"))
        headers = raw_auth_headers(pair["access_token"])
        pid = str(
            (
                await seed_app_bound_project(
                    repository,
                    user_id=account_id_from_pair(pair),
                    app=app,
                    monkeypatch=monkeypatch,
                )
            ).project_id
        )
        response = client.post(
            "/search",
            json={"project_id": pid, "query": "test query", "fanout": True},
            headers=headers,
        )

    assert response.status_code == 200
    data = response.json()
    assert data["provider"] == "reliable_provider"
    assert data["participating_providers"] == ["reliable_provider"]
    assert len(data["results"]) == 1
    assert data["results"][0]["title"] == "Reliable Hit"


async def test_fanout_search_when_all_providers_fail_returns_500(
    monkeypatch: pytest.MonkeyPatch,
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    """AC: When every provider raises, the first error surfaces as a 500."""
    # Use one Agent account for the search.
    first = FakeSearchAdapter("flaky-a", fail=True)
    second = FakeSearchAdapter("flaky-b", fail=True)
    app = create_app([first, second], repository=repository)

    with TestClient(app) as client:
        pair = register_and_login(client, temp_email("fanout-allfail"))
        headers = raw_auth_headers(pair["access_token"])
        pid = str(
            (
                await seed_app_bound_project(
                    repository,
                    user_id=account_id_from_pair(pair),
                    app=app,
                    monkeypatch=monkeypatch,
                )
            ).project_id
        )
        response = client.post(
            "/search",
            json={"project_id": pid, "query": "test query", "fanout": True},
            headers=headers,
        )

    assert response.status_code == 500
    assert "all search providers failed" in response.json()["detail"]
    assert first.search_calls == 1
    assert second.search_calls == 1


async def test_fanout_search_without_any_adapter_returns_503(
    monkeypatch: pytest.MonkeyPatch,
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    """AC: Fanout with no configured providers keeps the vault-hint 503."""
    # Anonymous call fails first. Agent call shows the 503 shape.
    app = create_app([], repository=repository)

    with TestClient(app) as client:
        assert (
            client.post("/search", json={"query": "test query", "fanout": True}).status_code == 401
        )
        pair = register_and_login(client, temp_email("fanout-empty"))
        headers = raw_auth_headers(pair["access_token"])
        pid = str(
            (
                await seed_app_bound_project(
                    repository,
                    user_id=account_id_from_pair(pair),
                    app=app,
                    monkeypatch=monkeypatch,
                )
            ).project_id
        )
        response = client.post(
            "/search",
            json={"project_id": pid, "query": "test query", "fanout": True},
            headers=headers,
        )

    assert response.status_code == 503
    assert "no provider is configured" in response.json()["detail"]


async def test_fanout_search_honors_provider_allow_list(
    monkeypatch: pytest.MonkeyPatch,
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    """AC: routing.providers restricts fanout participation to the allow-list."""
    # Use one Agent account for the search.
    p1 = FakeSearchAdapter(
        "p1",
        [SearchResult(title="P1", url=AnyHttpUrl("https://example.com/1"), snippet="1")],
    )
    p2 = FakeSearchAdapter(
        "p2",
        [SearchResult(title="P2", url=AnyHttpUrl("https://example.com/2"), snippet="2")],
    )
    app = create_app([p1, p2], repository=repository)

    with TestClient(app) as client:
        pair = register_and_login(client, temp_email("fanout-allow"))
        headers = raw_auth_headers(pair["access_token"])
        pid = str(
            (
                await seed_app_bound_project(
                    repository,
                    user_id=account_id_from_pair(pair),
                    app=app,
                    monkeypatch=monkeypatch,
                )
            ).project_id
        )
        response = client.post(
            "/search",
            json={
                "project_id": pid,
                "query": "allow-list query",
                "fanout": True,
                "routing": {"mode": "fanout", "providers": ["p1"]},
            },
            headers=headers,
        )

    assert response.status_code == 200
    data = response.json()
    assert data["provider"] == "p1"
    assert data["participating_providers"] == ["p1"]
    assert p1.search_calls == 1
    assert p2.search_calls == 0


async def test_single_provider_require_does_not_fanout(
    monkeypatch: pytest.MonkeyPatch,
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    """When a caller explicitly chooses a provider with mode=require, only that provider runs."""
    # Use one Agent account for the search.
    p1 = FakeSearchAdapter(
        "p1",
        [SearchResult(title="P1", url=AnyHttpUrl("https://example.com/1"), snippet="1")],
    )
    p2 = FakeSearchAdapter(
        "p2",
        [SearchResult(title="P2", url=AnyHttpUrl("https://example.com/2"), snippet="2")],
    )
    app = create_app([p1, p2], repository=repository)

    with TestClient(app) as client:
        pair = register_and_login(client, temp_email("fanout-require"))
        headers = raw_auth_headers(pair["access_token"])
        pid = str(
            (
                await seed_app_bound_project(
                    repository,
                    user_id=account_id_from_pair(pair),
                    app=app,
                    monkeypatch=monkeypatch,
                )
            ).project_id
        )
        response = client.post(
            "/search",
            json={
                "project_id": pid,
                "query": "explicit provider query",
                "routing": {"mode": "require", "providers": ["p2"]},
            },
            headers=headers,
        )

    assert response.status_code == 200
    data = response.json()
    assert data["provider"] == "p2"
    assert p1.search_calls == 0
    assert p2.search_calls == 1


async def test_fanout_search_returns_waterfall_and_records_activity_telemetry(
    monkeypatch: pytest.MonkeyPatch,
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    """Fanout search returns structured per-provider waterfall trace and
    records aggregated usage.
    """
    # Use one Agent account for the search.
    p1 = FakeSearchAdapter(
        "p1",
        [SearchResult(title="P1", url=AnyHttpUrl("https://example.com/1"), snippet="1")],
    )
    p2 = FakeSearchAdapter(
        "p2",
        [SearchResult(title="P2", url=AnyHttpUrl("https://example.com/2"), snippet="2")],
    )
    app = create_app([p1, p2], repository=repository)

    with TestClient(app) as client:
        pair = register_and_login(client, temp_email("fanout-water"))
        headers = raw_auth_headers(pair["access_token"])
        pid = str(
            (
                await seed_app_bound_project(
                    repository,
                    user_id=account_id_from_pair(pair),
                    app=app,
                    monkeypatch=monkeypatch,
                )
            ).project_id
        )
        response = client.post(
            "/search",
            json={"project_id": pid, "query": "waterfall trace query", "fanout": True},
            headers=headers,
        )

    assert response.status_code == 200
    data = response.json()
    assert "waterfall" in data
    assert len(data["waterfall"]) == 2
    providers_in_waterfall = {item["provider"] for item in data["waterfall"]}
    assert providers_in_waterfall == {"p1", "p2"}
    for item in data["waterfall"]:
        assert item["status"] == "success"
        assert item["results_count"] == 1
        assert item["latency_ms"] >= 0

    recent = await repository.recent_installation_usage(limit=10)
    aggregated_events = [e for e in recent if e.provider == "aggregated"]
    assert len(aggregated_events) == 1
    assert aggregated_events[0].status.value == "success"
    assert aggregated_events[0].operation.value == "search"


# ---------------------------------------------------------------------------
# OpenTelemetry tracing (feature/open-telemetry, Tester-owned).
# ---------------------------------------------------------------------------


def _trace_id_of(response: object) -> str:
    header = response.headers["x-trace-id"]
    assert re.fullmatch(r"[0-9a-f]{32}", header) is not None
    return header


async def test_fanout_trace_has_sibling_providers_and_partial_outcome(
    monkeypatch: pytest.MonkeyPatch,
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    # Use one Agent account for search and trace reads.
    failing = FakeSearchAdapter("flaky_provider", fail=True)
    working = FakeSearchAdapter(
        "reliable_provider",
        [
            SearchResult(
                title="Reliable Hit",
                url=AnyHttpUrl("https://example.com/reliable"),
                snippet="Reliable content",
            )
        ],
    )
    await allow_full_trace_capture(repository)
    app = create_app([failing, working], repository=repository)

    with TestClient(app) as client:
        pair = register_and_login(client, temp_email("fanout-partial"))
        headers = raw_auth_headers(pair["access_token"])
        pid = str(
            (
                await seed_app_bound_project(
                    repository,
                    user_id=account_id_from_pair(pair),
                    app=app,
                    monkeypatch=monkeypatch,
                )
            ).project_id
        )
        response = client.post(
            "/search",
            json={"project_id": pid, "query": "partial query", "fanout": True},
            headers=headers,
        )
        assert response.status_code == 200
        trace_id = _trace_id_of(response)
        detail = client.get(f"/api/v1/projects/{pid}/traces/{trace_id}", headers=headers).json()

    assert detail["outcome"] == "partial"
    assert detail["input"] == "partial query"
    assert detail["output"]["kind"] == "search_results"
    assert len(detail["output"]["results"]) == 1
    spans = detail["spans"]
    roots = [span for span in spans if span["parent_span_id"] is None]
    assert len(roots) == 1
    assert roots[0]["name"] == "POST /search"
    providers = [span for span in spans if span["name"] == "polyweb.provider"]
    assert len(providers) == 2
    results = [span for span in spans if span["name"] == "polyweb.results"]
    assert len(results) == 1
    failed = next(span for span in providers if span["error"] is not None)
    assert failed["outcome"] == "error"
    assert failed["error"]["type"] == "RuntimeError"
    succeeded = next(span for span in providers if span["error"] is None)
    assert succeeded["outcome"] == "success"


async def test_fanout_success_trace_has_one_root_and_two_provider_children(
    monkeypatch: pytest.MonkeyPatch,
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    # Use one Agent account for search and trace reads.
    p1 = FakeSearchAdapter(
        "p1",
        [SearchResult(title="P1", url=AnyHttpUrl("https://example.com/1"), snippet="1")],
    )
    p2 = FakeSearchAdapter(
        "p2",
        [SearchResult(title="P2", url=AnyHttpUrl("https://example.com/2"), snippet="2")],
    )
    await allow_full_trace_capture(repository)
    app = create_app([p1, p2], repository=repository)

    with TestClient(app) as client:
        pair = register_and_login(client, temp_email("fanout-ok"))
        headers = raw_auth_headers(pair["access_token"])
        pid = str(
            (
                await seed_app_bound_project(
                    repository,
                    user_id=account_id_from_pair(pair),
                    app=app,
                    monkeypatch=monkeypatch,
                )
            ).project_id
        )
        response = client.post(
            "/search",
            json={"project_id": pid, "query": "fanout query", "fanout": True},
            headers=headers,
        )
        assert response.status_code == 200
        assert response.json()["provider"] == "aggregated"
        trace_id = _trace_id_of(response)
        detail = client.get(f"/api/v1/projects/{pid}/traces/{trace_id}", headers=headers).json()

    assert detail["outcome"] == "success"
    assert detail["result_count"] == 2
    providers = [span for span in detail["spans"] if span["name"] == "polyweb.provider"]
    assert len(providers) == 2
    assert all(span["outcome"] == "success" for span in providers)


async def test_fanout_all_fail_writes_error_trace_without_results(
    monkeypatch: pytest.MonkeyPatch,
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    # Use one Agent account for search and trace reads.
    first = FakeSearchAdapter("flaky-a", fail=True)
    second = FakeSearchAdapter("flaky-b", fail=True)
    await allow_full_trace_capture(repository)
    app = create_app([first, second], repository=repository)

    with TestClient(app) as client:
        pair = register_and_login(client, temp_email("fanout-doom"))
        headers = raw_auth_headers(pair["access_token"])
        pid = str(
            (
                await seed_app_bound_project(
                    repository,
                    user_id=account_id_from_pair(pair),
                    app=app,
                    monkeypatch=monkeypatch,
                )
            ).project_id
        )
        response = client.post(
            "/search",
            json={"project_id": pid, "query": "doomed query", "fanout": True},
            headers=headers,
        )
        assert response.status_code == 500
        trace_id = _trace_id_of(response)
        detail = client.get(f"/api/v1/projects/{pid}/traces/{trace_id}", headers=headers).json()

    assert detail["outcome"] == "error"
    assert detail["output"] is None
    assert detail["result_count"] is None
    providers = [span for span in detail["spans"] if span["name"] == "polyweb.provider"]
    assert len(providers) == 2
    assert all(span["outcome"] == "error" for span in providers)


async def test_fanout_excludes_search_off_provider_without_call(
    monkeypatch: pytest.MonkeyPatch,
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    off = FakeSearchAdapter(
        "exa",
        [SearchResult(title="Exa", url=AnyHttpUrl("https://example.com/exa"), snippet="e")],
    )
    on = FakeSearchAdapter(
        "brave",
        [SearchResult(title="Brave", url=AnyHttpUrl("https://example.com/brave"), snippet="b")],
    )
    await repository.set_runtime_setting(
        "provider.exa", {"config": {"enable_mask": 5, "support_mask": 7, "priority": 100}}
    )
    app = create_app([off, on], repository=repository)

    with TestClient(app) as client:
        pair = register_and_login(client, temp_email("fanout-scope"))
        headers = raw_auth_headers(pair["access_token"])
        pid = str(
            (
                await seed_app_bound_project(
                    repository,
                    user_id=account_id_from_pair(pair),
                    app=app,
                    monkeypatch=monkeypatch,
                )
            ).project_id
        )
        response = client.post(
            "/search",
            json={"project_id": pid, "query": "fanout scope", "fanout": True},
            headers=headers,
        )

    assert response.status_code == 200
    data = response.json()
    assert data["participating_providers"] == ["brave"]
    assert off.search_calls == 0
    assert on.search_calls == 1


async def test_fanout_with_no_eligible_candidate_returns_503(
    monkeypatch: pytest.MonkeyPatch,
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    first = FakeSearchAdapter(
        "exa",
        [SearchResult(title="Exa", url=AnyHttpUrl("https://example.com/exa"), snippet="e")],
    )
    second = FakeSearchAdapter(
        "brave",
        [SearchResult(title="Brave", url=AnyHttpUrl("https://example.com/brave"), snippet="b")],
    )
    await repository.set_runtime_setting(
        "provider.exa", {"config": {"enable_mask": 0, "support_mask": 7, "priority": 100}}
    )
    await repository.set_runtime_setting(
        "provider.brave", {"config": {"enable_mask": 0, "support_mask": 3, "priority": 100}}
    )
    app = create_app([first, second], repository=repository)

    with TestClient(app) as client:
        pair = register_and_login(client, temp_email("fanout-nocand"))
        headers = raw_auth_headers(pair["access_token"])
        pid = str(
            (
                await seed_app_bound_project(
                    repository,
                    user_id=account_id_from_pair(pair),
                    app=app,
                    monkeypatch=monkeypatch,
                )
            ).project_id
        )
        response = client.post(
            "/search",
            json={"project_id": pid, "query": "no candidate", "fanout": True},
            headers=headers,
        )

    assert response.status_code == 503
    body = response.json()
    assert body["code"] == "provider_disabled"
    assert body["retryable"] is False
    assert body["detail"] == "Brave Search, Exa are disabled globally in System Providers"
    assert first.search_calls == 0
    assert second.search_calls == 0


async def _reset_fanout_caches() -> None:
    from polyweb.services.monitoring import clear_quota_poll_cache
    from polyweb.services.provider_runtime import clear_config_cache

    clear_config_cache()
    clear_quota_poll_cache()


async def test_pinned_fanout_reads_only_subset(
    monkeypatch: pytest.MonkeyPatch, repository: SQLiteRepository, auth_secret: str
) -> None:
    """M4: fanout with providers=[A,B] queries only the subset (batch name lists)."""
    from polyweb.services.monitoring import clear_quota_poll_cache
    from polyweb.services.provider_runtime import clear_config_cache

    await _reset_fanout_caches()
    try:
        adapters = [
            FakeSearchAdapter(
                name,
                [
                    SearchResult(
                        title=name, url=AnyHttpUrl(f"https://example.com/{name}"), snippet=name
                    )
                ],
            )
            for name in ("p1", "p2", "p3", "p4")
        ]
        app = create_app(adapters, repository=repository)
        health_names: list[list[str]] = []
        quota_names: list[list[str]] = []
        orig_health = SQLiteRepository.latest_health_batch
        orig_quota = SQLiteRepository.latest_quota_batch
        orig_scoped_quota = SQLiteRepository.latest_quota

        async def _spy_health(self: SQLiteRepository, providers: list[str]) -> dict:
            health_names.append(list(providers))
            return await orig_health(self, providers)

        async def _spy_quota(self: SQLiteRepository, providers: list[str]) -> dict:
            quota_names.append(list(providers))
            return await orig_quota(self, providers)

        # A2: quota is read per bound credential, not as a global name batch;
        # every scoped read is recorded under its provider name.
        async def _spy_scoped_quota(self: SQLiteRepository, provider: str, **kwargs):
            quota_names.append([provider])
            return await orig_scoped_quota(self, provider, **kwargs)

        SQLiteRepository.latest_health_batch = _spy_health
        SQLiteRepository.latest_quota_batch = _spy_quota
        SQLiteRepository.latest_quota = _spy_scoped_quota
        try:
            with TestClient(app) as client:
                pair = register_and_login(client, temp_email("fanout-pinned"))
                headers = raw_auth_headers(pair["access_token"])
                pid = str(
                    (
                        await seed_app_bound_project(
                            repository,
                            user_id=account_id_from_pair(pair),
                            app=app,
                            monkeypatch=monkeypatch,
                        )
                    ).project_id
                )
                response = client.post(
                    "/search",
                    json={
                        "project_id": pid,
                        "query": "pinned subset",
                        "fanout": True,
                        "routing": {"mode": "fanout", "providers": ["p1", "p2"]},
                    },
                    headers=headers,
                )
        finally:
            SQLiteRepository.latest_health_batch = orig_health
            SQLiteRepository.latest_quota_batch = orig_quota
            SQLiteRepository.latest_quota = orig_scoped_quota
        assert response.status_code == 200
        data = response.json()
        assert data["participating_providers"] == ["p1", "p2"]
        assert [a.search_calls for a in adapters] == [1, 1, 0, 0]
        assert health_names, "expected at least one health batch"
        assert quota_names, "expected at least one quota read"
        for seen in health_names:
            assert set(seen) <= {"p1", "p2"}, f"health batch leaked: {seen}"
        for seen in quota_names:
            assert set(seen) <= {"p1", "p2"}, f"quota batch leaked: {seen}"
        assert any(set(seen) == {"p1", "p2"} for seen in health_names)
        assert {name for seen in quota_names for name in seen} == {"p1", "p2"}
    finally:
        clear_config_cache()
        clear_quota_poll_cache()


async def test_fanout_partial_failure_detailed_contract(
    monkeypatch: pytest.MonkeyPatch,
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    """E7: one failure preserves results, waterfall, RRF output, and partial trace."""
    from polyweb.services.monitoring import clear_quota_poll_cache
    from polyweb.services.provider_runtime import clear_config_cache

    await _reset_fanout_caches()
    try:
        failing = FakeSearchAdapter("flaky_provider", fail=True)
        working = FakeSearchAdapter(
            "reliable_provider",
            [
                SearchResult(
                    title="Reliable Hit",
                    url=AnyHttpUrl("https://example.com/reliable"),
                    snippet="Reliable content",
                )
            ],
        )
        await allow_full_trace_capture(repository)
        app = create_app([failing, working], repository=repository)
        with TestClient(app) as client:
            pair = register_and_login(client, temp_email("fanout-partial2"))
            headers = raw_auth_headers(pair["access_token"])
            pid = str(
                (
                    await seed_app_bound_project(
                        repository,
                        user_id=account_id_from_pair(pair),
                        app=app,
                        monkeypatch=monkeypatch,
                    )
                ).project_id
            )
            response = client.post(
                "/search",
                json={"project_id": pid, "query": "partial query", "fanout": True},
                headers=headers,
            )
            assert response.status_code == 200
            data = response.json()
            assert data["participating_providers"] == ["reliable_provider"]
            assert len(data["results"]) == 1
            assert data["results"][0]["title"] == "Reliable Hit"
            assert len(data["waterfall"]) == 2
            by_provider = {item["provider"]: item for item in data["waterfall"]}
            assert set(by_provider) == {"flaky_provider", "reliable_provider"}
            assert by_provider["reliable_provider"]["status"] == "success"
            assert by_provider["reliable_provider"]["results_count"] == 1
            assert by_provider["flaky_provider"]["status"] == "failed"
            assert by_provider["flaky_provider"]["results_count"] == 0
            assert by_provider["flaky_provider"]["error"] is not None
            assert "simulated failure" in by_provider["flaky_provider"]["error"]
            assert [item["provider"] for item in data["waterfall"]] == [
                "flaky_provider",
                "reliable_provider",
            ]
            trace_id = response.headers["x-trace-id"]
            detail = client.get(f"/api/v1/projects/{pid}/traces/{trace_id}", headers=headers).json()
        assert detail["outcome"] == "partial"
        assert detail["output"]["kind"] == "search_results"
        assert len(detail["output"]["results"]) == 1
        spans = detail["spans"]
        providers = [s for s in spans if s["name"] == "polyweb.provider"]
        assert len(providers) == 2
        failed = next(s for s in providers if s["error"] is not None)
        assert failed["outcome"] == "error"
        assert failed["error"]["type"] == "RuntimeError"
        succeeded = next(s for s in providers if s["error"] is None)
        assert succeeded["outcome"] == "success"
        assert failing.search_calls == 1
        assert working.search_calls == 1
    finally:
        clear_config_cache()
        clear_quota_poll_cache()


async def test_fanout_all_fail_first_error_deterministic(
    monkeypatch: pytest.MonkeyPatch,
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    """E7: all-fail gives REST 500 with the first candidate error in order."""
    from polyweb.services.monitoring import clear_quota_poll_cache
    from polyweb.services.provider_runtime import clear_config_cache

    await _reset_fanout_caches()
    try:
        first = FakeSearchAdapter("flaky-a", fail=True)
        second = FakeSearchAdapter("flaky-b", fail=True)
        await allow_full_trace_capture(repository)
        app = create_app([first, second], repository=repository)
        with TestClient(app) as client:
            pair = register_and_login(client, temp_email("fanout-doom2"))
            headers = raw_auth_headers(pair["access_token"])
            pid = str(
                (
                    await seed_app_bound_project(
                        repository,
                        user_id=account_id_from_pair(pair),
                        app=app,
                        monkeypatch=monkeypatch,
                    )
                ).project_id
            )
            response = client.post(
                "/search",
                json={"project_id": pid, "query": "doomed query", "fanout": True},
                headers=headers,
            )
            assert response.status_code == 500
            detail_text = response.json()["detail"]
            assert "all search providers failed" in detail_text
            assert "flaky-a" in detail_text
            trace_id = response.headers.get("x-trace-id")
            if trace_id is not None:
                detail = client.get(
                    f"/api/v1/projects/{pid}/traces/{trace_id}", headers=headers
                ).json()
                assert detail["outcome"] == "error"
                providers = [s for s in detail["spans"] if s["name"] == "polyweb.provider"]
                assert len(providers) == 2
                assert all(s["outcome"] == "error" for s in providers)
        assert first.search_calls == 1
        assert second.search_calls == 1
    finally:
        clear_config_cache()
        clear_quota_poll_cache()


async def test_fanout_search_reports_per_leg_billing_aggregate_usage_and_consistent_trace_timing(
    monkeypatch: pytest.MonkeyPatch, repository: SQLiteRepository, auth_secret: str
) -> None:
    """POLYWEBMCP-81: billed, free, unknown, and failed legs + consistent trace timing."""
    import asyncio
    from uuid import UUID

    import httpx
    from pydantic import SecretStr

    from polyweb.adapters.exa import ExaAdapter
    from polyweb.adapters.keenable import KeenableAdapter
    from polyweb.adapters.tinyfish import TinyfishAdapter
    from polyweb.services.execution import _AttemptSeam

    class _UnmeteredCustomAdapter(FakeSearchAdapter):
        async def search(self, request: SearchRequest) -> SearchResponse:
            self.search_calls += 1
            await asyncio.sleep(0.03)
            return SearchResponse(
                query=request.query, provider=self.name, results=self._results, total_results=1
            )

    async def _wire(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if "keenable" in host:
            await asyncio.sleep(0.04)
            hit = {"title": "Keen", "url": "https://example.com/keenable", "snippet": "k"}
            return httpx.Response(
                200, json={"results": [hit], "usage": {"credits": 1, "paid": True}}
            )
        if "exa" in host:
            await asyncio.sleep(0.05)
            hit = {"title": "Exa", "url": "https://example.com/exa", "id": "e1", "score": 0.9}
            return httpx.Response(200, json={"results": [hit], "costDollars": {"total": 0.01}})
        if "tinyfish" in host:
            await asyncio.sleep(0.03)
            hit = {"title": "Tiny", "url": "https://example.com/tinyfish", "snippet": "t"}
            return httpx.Response(
                200, json={"query": "q", "results": [hit], "total_results": 1, "page": 0}
            )
        return httpx.Response(404)

    orig_reserve = _AttemptSeam.reserve

    async def _delayed_keenable_reserve(self: _AttemptSeam) -> object:
        if self._leg.provider == "keenable":
            await asyncio.sleep(0.12)
        return await orig_reserve(self)

    orig_async_send = httpx.AsyncHTTPTransport.handle_async_request

    async def _stub_send(self: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        if request.url.host in ("testserver", "127.0.0.1", "localhost"):
            return await orig_async_send(self, request)
        return await _wire(request)

    monkeypatch.setattr(_AttemptSeam, "reserve", _delayed_keenable_reserve)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _stub_send)

    http_client = httpx.AsyncClient()
    adapters = [
        KeenableAdapter(http_client, api_key=SecretStr("keenable-test-key")),
        ExaAdapter(http_client, api_key=SecretStr("exa-test-key")),
        TinyfishAdapter(http_client, api_key=SecretStr("tinyfish-test-key")),
        _UnmeteredCustomAdapter(
            "unmetered_custom",
            [
                SearchResult(
                    title="Custom", url=AnyHttpUrl("https://example.com/custom"), snippet="c"
                )
            ],
        ),
        FakeSearchAdapter("flaky_leg", fail=True),
    ]
    await allow_full_trace_capture(repository)
    app = create_app(adapters, repository=repository)
    try:
        with TestClient(app) as client:
            pair = register_and_login(client, temp_email("fanout-billing"))
            headers = raw_auth_headers(pair["access_token"])
            seeded = await seed_app_bound_project(
                repository, user_id=account_id_from_pair(pair), app=app, monkeypatch=monkeypatch
            )
            pid = str(seeded.project_id)
            response = client.post(
                "/search",
                json={"project_id": pid, "query": "fanout billing", "fanout": True},
                headers=headers,
            )
            assert response.status_code == 200, response.text
            data = response.json()
            detail = client.get(
                f"/api/v1/projects/{pid}/traces/{_trace_id_of(response)}", headers=headers
            ).json()
    finally:
        await http_client.aclose()

    by_provider = {item["provider"]: item for item in data["waterfall"]}
    assert set(by_provider) == {"keenable", "exa", "tinyfish", "unmetered_custom", "flaky_leg"}

    # Billed legs report usage and charges; free leg is zero; unknown and failed are null.
    exa_row, keen_row, tiny_row = (
        by_provider["exa"],
        by_provider["keenable"],
        by_provider["tinyfish"],
    )
    assert exa_row["cost_credits"] == pytest.approx(0.01)
    assert Decimal(exa_row["cost_usd"]) == Decimal("0.01")
    assert (exa_row["cost_source"], exa_row["usage"]["unit_kind"]) == ("reported", "USD")
    keenable_usd = Decimal(keen_row["cost_usd"])
    assert keen_row["cost_credits"] == pytest.approx(1.0) and keenable_usd > 0
    assert (keen_row["cost_source"], keen_row["usage"]["unit_kind"]) == ("estimated", "CREDIT")
    assert tiny_row["cost_credits"] == 0.0 and Decimal(tiny_row["cost_usd"]) == Decimal("0")
    assert (tiny_row["cost_source"], tiny_row["usage"]["unit_kind"]) == ("estimated", "REQUEST")
    for absent_leg in ("unmetered_custom", "flaky_leg"):
        row = by_provider[absent_leg]
        assert all(row[k] is None for k in ("cost_credits", "cost_usd", "cost_source", "usage"))
    assert by_provider["flaky_leg"]["status"] == "failed"

    # Aggregate usage sums priced legs and tracks unpriced legs without DB double-counting.
    usage = data["usage"]
    assert usage is not None and usage["provider"] == "aggregated"
    assert (usage["unit_kind"], Decimal(usage["units"])) == ("USD", Decimal("0.01") + keenable_usd)
    assert (Decimal(usage["cost_usd"]), usage["cost_source"]) == (
        Decimal("0.01") + keenable_usd,
        "estimated",
    )
    assert (Decimal(exa_row["usage"]["cost_usd"]), exa_row["usage"]["cost_source"]) == (
        Decimal("0.01"),
        "reported",
    )
    assert Decimal(tiny_row["usage"]["cost_usd"]) == Decimal("0")
    assert usage["metadata"]["unpriced_providers"] == ["unmetered_custom"]
    assert usage["metadata"]["cost_complete"] is False

    totals = {t.provider: t for t in await repository.project_usage_totals(project_id=UUID(pid))}
    assert set(totals) == {"keenable", "exa", "tinyfish"}
    assert (totals["exa"].event_count, totals["exa"].cost_usd) == (1, Decimal("0.01"))
    assert (totals["keenable"].event_count, totals["keenable"].cost_usd) == (1, keenable_usd)
    assert (totals["tinyfish"].event_count, totals["tinyfish"].cost_usd) == (1, Decimal("0"))

    # Waterfall latency_ms equals polyweb.provider; provider_latency_ms tracks provider.http.
    prov_spans = {s["provider"]: s for s in detail["spans"] if s["name"] == "polyweb.provider"}
    for name, row in by_provider.items():
        assert row["latency_ms"] == prov_spans[name]["duration_ms"]
    keen_http = next(
        s
        for s in detail["spans"]
        if s["name"] == "polyweb.provider.http"
        and s["parent_span_id"] == prov_spans["keenable"]["span_id"]
    )
    assert keen_row["latency_ms"] >= 150
    assert keen_row["latency_ms"] - keen_http["duration_ms"] >= 90
    assert keen_row["latency_ms"] - keen_row["provider_latency_ms"] >= 90
    assert abs(keen_row["provider_latency_ms"] - keen_http["duration_ms"]) <= 25
    assert keen_row["usage"]["latency_ms"] == keen_row["provider_latency_ms"]


class _PricedCacheAdapter(FakeSearchAdapter):
    """Test adapter supporting scripted failures, retries, paid/free/unpriced search, and fetch."""

    def __init__(
        self,
        name: str,
        *,
        usd: Decimal | None = None,
        free: bool = False,
        fetch_usd: Decimal | None = None,
        scripted: list[Exception | None] | None = None,
        runner: ResilientRunner | None = None,
        auth_mode: object | None = None,
        catalog_unit: object | None = None,
    ) -> None:
        url = AnyHttpUrl(f"https://docs.example.com/{name}")
        super().__init__(name, [SearchResult(title=f"{name} doc", url=url, snippet=f"Ref {name}")])
        self._usd, self._free, self._fetch_usd = usd, free, fetch_usd
        self._scripted, self._runner, self.fetch_calls = list(scripted or ()), runner, 0
        self._auth_mode, self._catalog_unit = auth_mode, catalog_unit

    @property
    def limit_auth_mode(self) -> object:
        from polyweb.models.provider_limits import AuthMode

        return self._auth_mode if self._auth_mode is not None else AuthMode.KEYED

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(search=True, fetch=self._fetch_usd is not None)

    @property
    def dispatch_runner(self) -> object | None:
        return self._runner

    async def _once(self, request: SearchRequest) -> SearchResponse:
        from polyweb.models.contracts import UnitKind

        self.search_calls += 1
        if self._scripted and (err := self._scripted.pop(0)) is not None:
            raise err
        now = datetime.now(UTC)
        if self._free:
            ev: UsageEvent | None = UsageEvent(
                provider=self.name,
                operation=UsageOperation.SEARCH,
                units=Decimal("1"),
                unit_kind=UnitKind.REQUEST,
                observed_at=now,
                metadata={"cost_usd": Decimal("0")},
            )
        elif self._usd is not None:
            ev = UsageEvent(
                provider=self.name,
                operation=UsageOperation.SEARCH,
                units=Decimal("1"),
                unit_kind=UnitKind.REQUEST,
                cost_usd=self._usd,
                observed_at=now,
            )
        elif isinstance(self._catalog_unit, UnitKind):
            ev = UsageEvent(
                provider=self.name,
                operation=UsageOperation.SEARCH,
                units=Decimal("1"),
                unit_kind=self._catalog_unit,
                observed_at=now,
            )
        else:
            ev = None
        return SearchResponse(
            query=request.query,
            provider=self.name,
            results=self._results,
            total_results=1,
            usage=ev,
        )

    async def search(self, request: SearchRequest) -> SearchResponse:
        if self._runner is not None:
            return await self._runner.run(self.name, lambda: self._once(request))
        return await self._once(request)

    async def fetch(self, request: FetchRequest) -> FetchResponse:
        from polyweb.models.contracts import FetchedDocument, UnitKind

        self.fetch_calls += 1
        now = datetime.now(UTC)
        doc = FetchedDocument(url=request.url, title="Guide", content="Reference.", fetched_at=now)
        ev = UsageEvent(
            provider=self.name,
            operation=UsageOperation.FETCH,
            units=self._fetch_usd or Decimal("0"),
            unit_kind=UnitKind.USD,
            observed_at=now,
        )
        return FetchResponse(provider=self.name, document=doc, usage=ev)


async def _setup_project_cache_client(
    client: TestClient, repo: SQLiteRepository, app: object, mp: pytest.MonkeyPatch, slug: str
) -> tuple[str, dict[str, str]]:
    pair = register_and_login(client, temp_email(slug))
    hdrs = raw_auth_headers(pair["access_token"])
    proj = await seed_app_bound_project(
        repo, user_id=account_id_from_pair(pair), app=app, monkeypatch=mp
    )
    pid = str(proj.project_id)
    rev = client.get(f"/api/v1/projects/{pid}/settings", headers=hdrs).json()["project_revision"]
    upd = client.put(
        f"/api/v1/projects/{pid}/settings",
        json={"expected_revision": rev, "execution": {"cache_scope": "project"}},
        headers=hdrs,
    )
    assert upd.status_code == 200
    return pid, hdrs


async def test_fanout_cache_savings_reconciles_paid_partial_retry_and_reporting(
    monkeypatch: pytest.MonkeyPatch, repository: SQLiteRepository, auth_secret: str
) -> None:
    """POLYWEBMCP-200 AC1/AC2/AC4: fanout savings ($0.004+$0.005=$0.009), retries, partials."""
    from uuid import UUID

    from polyweb.models.contracts import ProviderError

    async def _no_sleep(_d: float) -> None:
        return None

    async with httpx.AsyncClient() as http_client:
        runner = ResilientRunner(http_client, max_attempts=2, base_delay=0.0, sleeper=_no_sleep)
        e503 = ProviderOperationError(
            ProviderError(
                provider="paid_b", code="http_error", message="503", retryable=True, status_code=503
            )
        )
        e429 = ProviderOperationError(
            ProviderError(provider="paid_a", code="rate_limited", message="429", status_code=429)
        )
        ebill = ProviderOperationError(
            ProviderError(
                provider="paid_a",
                code="fetch_failed",
                message="billed",
                details={"actual_usd": "0.004"},
            )
        )
        paid_a = _PricedCacheAdapter(
            "paid_a", usd=Decimal("0.004"), scripted=[None, None, e429, ebill]
        )
        paid_b = _PricedCacheAdapter(
            "paid_b", usd=Decimal("0.005"), scripted=[None, e503, None, None, None], runner=runner
        )
        await allow_full_trace_capture(repository)
        app = create_app([paid_a, paid_b], repository=repository)
        with TestClient(app) as client:
            pid, hdrs = await _setup_project_cache_client(
                client, repository, app, monkeypatch, "fanout-200"
            )

            def post(q: str) -> httpx.Response:
                return client.post(
                    "/search", json={"project_id": pid, "query": q, "fanout": True}, headers=hdrs
                )

            # 1. AC1: Paid fanout ($0.004 + $0.005 = $0.009) miss -> exact hit, zero upstream calls
            m1, h1 = post("python asyncio guide"), post("python asyncio guide")
            assert m1.status_code == 200 and h1.status_code == 200
            d_h1 = h1.json()
            assert Decimal(m1.json()["usage"]["cost_usd"]) == Decimal("0.009")
            assert d_h1["cache"]["cached"] is True and d_h1["cache"]["tier"] == "exact"
            assert Decimal(d_h1["cache"]["estimated_savings_usd"]) == Decimal("0.009")
            assert Decimal(d_h1["usage"]["cost_usd"]) == Decimal("0")
            assert Decimal(d_h1["usage"]["metadata"]["estimated_savings_usd"]) == Decimal("0.009")
            assert (paid_a.search_calls, paid_b.search_calls) == (1, 1)
            tr_h1 = client.get(
                f"/api/v1/projects/{pid}/traces/{_trace_id_of(h1)}", headers=hdrs
            ).json()
            assert Decimal(tr_h1["cache_savings_usd"]) == Decimal("0.009")
            assert tr_h1["billed"] is False

            # 2. AC2: Retry (503->200) -> $0.009; partial 429 -> $0.005; partial billed -> $0.009
            for q, exp_sav in (
                ("sqlite wal guide", Decimal("0.009")),
                ("fastapi dependency guide", Decimal("0.005")),
                ("pytest fixture guide", Decimal("0.009")),
            ):
                miss, hit = post(q), post(q)
                assert miss.status_code == 200 and hit.status_code == 200
                assert Decimal(hit.json()["cache"]["estimated_savings_usd"]) == exp_sav
            assert (paid_a.search_calls, paid_b.search_calls) == (4, 5)

            # 3. AC4: Persisted metrics, timeline, hot queries, and billed spend agree ($0.032)
            metrics = client.get(
                f"/api/v1/projects/{pid}/cache/metrics?window=24h", headers=hdrs
            ).json()
            assert Decimal(metrics["estimated_savings_usd"]) == Decimal("0.032")
            assert metrics["unpriced_hits"] == 0 and metrics["total_hits"] == 4
            t_sum = sum((Decimal(b["savings_usd"]) for b in metrics["timeline"]), Decimal("0"))
            q_sum = sum(
                (Decimal(q["estimated_savings_usd"]) for q in metrics["hot_queries"]), Decimal("0")
            )
            assert t_sum == Decimal("0.032") and q_sum == Decimal("0.032")
            spend: dict[str, Decimal] = {}
            for row in await repository.project_usage_totals(project_id=UUID(pid)):
                spend[row.provider] = spend.get(row.provider, Decimal("0")) + (
                    row.cost_usd or Decimal("0")
                )
            assert spend == {"paid_a": Decimal("0.012"), "paid_b": Decimal("0.020")}


async def test_cache_savings_unavailable_vs_free_and_single_and_fetch(
    monkeypatch: pytest.MonkeyPatch, repository: SQLiteRepository, auth_secret: str
) -> None:
    """POLYWEBMCP-200 AC3/AC4: unavailable pricing != $0 free; single search & fetch preserved."""
    paid_adp = _PricedCacheAdapter("paid_leg", usd=Decimal("0.005"), fetch_usd=Decimal("0.0038"))
    adps = [
        _PricedCacheAdapter("free_leg", free=True),
        _PricedCacheAdapter("unpriced_leg"),
        paid_adp,
    ]
    await allow_full_trace_capture(repository)
    app = create_app(adps, repository=repository)
    with TestClient(app) as client:
        pid, hdrs = await _setup_project_cache_client(
            client, repository, app, monkeypatch, "unpriced-200"
        )

        def req_s(q: str, mode: str, provs: list[str]) -> httpx.Response:
            body = {"project_id": pid, "query": q, "routing": {"mode": mode, "providers": provs}}
            return client.post("/search", json=body, headers=hdrs)

        # 1. Free ($0) vs unavailable (single & mixed fanout) vs paid single search & fetch
        assert req_s("free topic", "require", ["free_leg"]).status_code == 200
        d_free = req_s("free topic", "require", ["free_leg"]).json()
        assert Decimal(d_free["cache"]["estimated_savings_usd"]) == Decimal("0")
        assert d_free["usage"]["metadata"]["estimated_savings_usd"] == "0"
        for q, mode, provs in (
            ("unpriced topic", "require", ["unpriced_leg"]),
            ("mixed free unpriced", "fanout", ["free_leg", "unpriced_leg"]),
        ):
            assert req_s(q, mode, provs).status_code == 200
            hit = req_s(q, mode, provs)
            body = hit.json()
            assert body["cache"]["cached"] is True and "estimated_savings_usd" not in body["cache"]
            assert "estimated_savings_usd" not in body["usage"]["metadata"]
            tr = client.get(
                f"/api/v1/projects/{pid}/traces/{_trace_id_of(hit)}", headers=hdrs
            ).json()
            assert tr["cache_savings_usd"] is None
        assert req_s("paid single", "require", ["paid_leg"]).status_code == 200
        h_paid = req_s("paid single", "require", ["paid_leg"]).json()
        assert Decimal(h_paid["cache"]["estimated_savings_usd"]) == Decimal("0.005")
        f_body = {
            "project_id": pid,
            "url": "https://docs.example.com/guide",
            "routing": {"mode": "require", "providers": ["paid_leg"]},
        }
        assert client.post("/fetch", json=f_body, headers=hdrs).status_code == 200
        h_fetch = client.post("/fetch", json=f_body, headers=hdrs).json()
        assert h_fetch["cache"]["cached"] is True and Decimal(
            h_fetch["cache"]["estimated_savings_usd"]
        ) == Decimal("0.0038")
        assert paid_adp.fetch_calls == 1

        # 2. Persisted metrics separate unpriced_hits from genuinely free and paid hits
        metrics = client.get(
            f"/api/v1/projects/{pid}/cache/metrics?window=24h", headers=hdrs
        ).json()
        assert metrics["total_hits"] == 5 and metrics["unpriced_hits"] == 2
        assert Decimal(metrics["estimated_savings_usd"]) == Decimal("0.0088")
        by_label = {q["label"]: q["estimated_savings_usd"] for q in metrics["hot_queries"]}
        assert Decimal(by_label["free topic"]) == Decimal("0")
        assert by_label["unpriced topic"] is None and by_label["mixed free unpriced"] is None
        assert Decimal(by_label["paid single"]) == Decimal("0.005")
        assert Decimal(by_label["https://docs.example.com/guide"]) == Decimal("0.0038")


async def test_cache_savings_real_catalog_keyless_mixed_and_fallback_chains(
    monkeypatch: pytest.MonkeyPatch, repository: SQLiteRepository, auth_secret: str
) -> None:
    """R2 regression: keyless tavily/keenable, keyed brave+keyless tavily replay, and fallbacks."""
    from polyweb.models.contracts import ProviderError, UnitKind
    from polyweb.models.provider_limits import AuthMode

    e429 = ProviderOperationError(
        ProviderError(provider="fb_a", code="rate_limited", message="429", status_code=429)
    )
    ebill = ProviderOperationError(
        ProviderError(
            provider="fb_c",
            code="fetch_failed",
            message="billed",
            details={"actual_usd": "0.004"},
        )
    )
    adps = [
        _PricedCacheAdapter("tavily", auth_mode=AuthMode.KEYLESS, catalog_unit=UnitKind.CREDIT),
        _PricedCacheAdapter("keenable", auth_mode=AuthMode.KEYLESS, catalog_unit=UnitKind.REQUEST),
        _PricedCacheAdapter("brave", auth_mode=AuthMode.KEYED, catalog_unit=UnitKind.REQUEST),
        _PricedCacheAdapter("fb_a", usd=Decimal("0.004"), scripted=[e429]),
        _PricedCacheAdapter("fb_b", usd=Decimal("0.005")),
        _PricedCacheAdapter("fb_c", usd=Decimal("0.004"), scripted=[ebill]),
        _PricedCacheAdapter("fb_d", usd=Decimal("0.005")),
    ]
    await allow_full_trace_capture(repository)
    app = create_app(adps, repository=repository)
    with TestClient(app) as client:
        pid, hdrs = await _setup_project_cache_client(
            client, repository, app, monkeypatch, "catalog-fallback-200"
        )

        def req_s(q: str, mode: str, provs: list[str], *, fb: bool = False) -> httpx.Response:
            routing = {"mode": mode, "providers": provs, "allow_fallback": fb}
            return client.post(
                "/search", json={"project_id": pid, "query": q, "routing": routing}, headers=hdrs
            )

        # 1. Keyless tavily & keyless tavily+keenable -> unavailable (never $0.008 or $0)
        for q, mode, provs in (
            ("keyless tavily", "require", ["tavily"]),
            ("keyless pair", "fanout", ["tavily", "keenable"]),
        ):
            assert req_s(q, mode, provs).status_code == 200
            hit = req_s(q, mode, provs).json()
            assert hit["cache"]["cached"] is True and "estimated_savings_usd" not in hit["cache"]

        # 2. Keyed brave ($0.005) + keyless tavily (None) -> $0.005 across usage, cache, and replay
        m_mix = req_s("brave plus keyless", "fanout", ["brave", "tavily"])
        assert m_mix.status_code == 200 and Decimal(m_mix.json()["usage"]["cost_usd"]) == Decimal(
            "0.005"
        )
        rid = m_mix.headers["X-Request-Id"]
        rep = client.get(f"/results/{rid}?project_id={pid}&view=summary", headers=hdrs)
        assert rep.status_code == 200 and Decimal(rep.json()["summary"]["cost_usd"]) == Decimal(
            "0.005"
        )
        h_mix = req_s("brave plus keyless", "fanout", ["brave", "tavily"]).json()
        assert Decimal(h_mix["cache"]["estimated_savings_usd"]) == Decimal("0.005")

        # 3. Sequential fallback: non-billable 429 -> $0.005; billable actual_usd=$0.004 -> $0.009
        for q, pair, expected in (
            ("fb unbilled", ["fb_a", "fb_b"], Decimal("0.005")),
            ("fb billed", ["fb_c", "fb_d"], Decimal("0.009")),
        ):
            m_fb = req_s(q, "require", pair, fb=True)
            assert m_fb.status_code == 200 and len(m_fb.json()["waterfall"]) == 2
            h_fb = req_s(q, "require", pair, fb=True).json()
            assert h_fb["cache"]["cached"] is True
            assert Decimal(h_fb["cache"]["estimated_savings_usd"]) == expected
