"""REST API smoke tests: routing, shapes, and OpenAPI docs without network.

Drives the real FastAPI app with stub adapters via the TestClient so no
provider keys or HTTP calls are needed.
"""

import re
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient

from polyweb.adapters.base import ProviderAdapter
from polyweb.infrastructure.resilience import ProviderOperationError
from polyweb.models.contracts import (
    CostEstimate,
    FetchedDocument,
    FetchRequest,
    FetchResponse,
    HealthStatus,
    ProviderCapabilities,
    ProviderError,
    SearchRequest,
    SearchResponse,
    SearchResult,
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
from tests.fixtures.execution import (
    allow_full_trace_capture,
    install_adapter_map,
    seed_execution_project,
    seed_provider_bindings,
)


async def _seed_bound_project(repository, *, user_id, app, monkeypatch):
    attribution = await seed_execution_project(repository, user_id=user_id)
    adapters = app.state._routes
    secrets: dict[str, str] = {}
    await seed_provider_bindings(
        repository,
        project_id=attribution.project_id,
        actor_id=attribution.actor_id,
        store=app.state.secret_store,
        providers=tuple(adapter.name for adapter in adapters),
        secrets=secrets,
    )
    install_adapter_map(monkeypatch, adapters, secrets=secrets)
    return attribution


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


async def test_search_endpoint_routes_and_returns_contract_shape(
    auth_secret: str,
    monkeypatch: pytest.MonkeyPatch,
    repository: SQLiteRepository,
) -> None:
    # Search now requires a verified principal with project membership.
    app = create_app([_StubAdapter("brave", fetch=False)], repository=repository)
    with TestClient(app) as client:
        pair = register_and_login(client, temp_email("rest-search"))
        pid = str(
            (
                await _seed_bound_project(
                    repository, user_id=account_id_from_pair(pair), app=app, monkeypatch=monkeypatch
                )
            ).project_id
        )
        response = client.post(
            "/search",
            json={"project_id": pid, "query": "python asyncio"},
            headers=raw_auth_headers(pair["access_token"]),
        )
    assert response.status_code == 200
    assert response.json()["provider"] == "brave"
    assert response.json()["results"][0]["title"] == "brave result"


async def test_fetch_endpoint_returns_document(
    auth_secret: str,
    monkeypatch: pytest.MonkeyPatch,
    repository: SQLiteRepository,
) -> None:
    app = create_app([_StubAdapter("youcom")], repository=repository)
    with TestClient(app) as client:
        pair = register_and_login(client, temp_email("rest-fetch"))
        pid = str(
            (
                await _seed_bound_project(
                    repository, user_id=account_id_from_pair(pair), app=app, monkeypatch=monkeypatch
                )
            ).project_id
        )
        response = client.post(
            "/fetch",
            json={"project_id": pid, "url": "https://example.com/page"},
            headers=raw_auth_headers(pair["access_token"]),
        )
    assert response.status_code == 200
    assert response.json()["provider"] == "youcom"
    assert response.json()["document"]["content"] == "youcom content"


async def test_search_without_any_adapter_returns_503(
    auth_secret: str,
    monkeypatch: pytest.MonkeyPatch,
    repository: SQLiteRepository,
) -> None:
    app = create_app([], repository=repository)
    with TestClient(app) as client:
        pair = register_and_login(client, temp_email("rest-empty"))
        pid = str(
            (
                await _seed_bound_project(
                    repository, user_id=account_id_from_pair(pair), app=app, monkeypatch=monkeypatch
                )
            ).project_id
        )
        response = client.post(
            "/search",
            json={"project_id": pid, "query": "anything"},
            headers=raw_auth_headers(pair["access_token"]),
        )
    assert response.status_code == 503
    assert "no provider is configured" in response.json()["detail"]


async def test_openapi_docs_are_served(
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    # Docs and openapi schema are public endpoints.
    app = create_app([_StubAdapter("brave", fetch=False)], repository=repository)
    with TestClient(app) as client:
        openapi = client.get("/openapi.json")
        assert openapi.status_code == 200
        assert client.get("/docs").status_code == 200
        assert client.get("/redoc").status_code == 200

        schemas = openapi.json()["components"]["schemas"]
        search_fields = list(schemas["SearchRequest"]["properties"])
        fetch_fields = list(schemas["FetchRequest"]["properties"])
        assert search_fields.index("providerOptions") == search_fields.index("routing") + 1
        assert fetch_fields.index("providerOptions") == fetch_fields.index("routing") + 1
        assert "tavily" not in search_fields
        assert "tavily" not in fetch_fields
        assert "tavily" in schemas["SearchProviderOptions"]["properties"]
        assert "tavily" in schemas["FetchProviderOptions"]["properties"]


async def test_rest_accepts_provider_options_without_changing_route_or_dropping_metadata(
    monkeypatch: pytest.MonkeyPatch,
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    class _ProviderOptionsAdapter(_StubAdapter):
        def __init__(self) -> None:
            super().__init__("brave", fetch=False)
            self.seen: SearchRequest | None = None

        async def search(self, request: SearchRequest) -> SearchResponse:
            self.seen = request
            response = await super().search(request)
            response.provider_metadata = {"request_id": "brave-search-1"}
            return response

    adapter = _ProviderOptionsAdapter()
    app = create_app([adapter], repository=repository)
    with TestClient(app) as client:
        pair = register_and_login(client, temp_email("rest-provider-options"))
        headers = raw_auth_headers(pair["access_token"])
        pid = str(
            (
                await _seed_bound_project(
                    repository, user_id=account_id_from_pair(pair), app=app, monkeypatch=monkeypatch
                )
            ).project_id
        )
        response = client.post(
            "/search",
            json={
                "project_id": pid,
                "query": "provider options",
                "providerOptions": {"exa": {"type": "deep-lite"}},
            },
            headers=headers,
        )

    assert response.status_code == 200
    assert response.json()["provider"] == "brave"
    assert response.json()["provider_metadata"] == {"request_id": "brave-search-1"}
    assert adapter.seen is not None
    assert adapter.seen.provider_options is not None
    assert adapter.seen.provider_options.exa is not None
    assert adapter.seen.provider_options.exa.type == "deep-lite"


def test_api_lifespan_cleans_up(auth_secret: str) -> None:
    closed: list[str] = []

    class _ClosingStub(_StubAdapter):
        async def aclose(self) -> None:
            closed.append(self.name)

    app = create_app([_ClosingStub("api_provider")])
    with TestClient(app):
        pass
    assert closed == ["api_provider"]


# ---------------------------------------------------------------------------
# OpenTelemetry tracing (feature/open-telemetry, Tester-owned).
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def repository(tmp_path: Path) -> AsyncIterator[SQLiteRepository]:
    repo = await SQLiteRepository.open(tmp_path / "api-traces.db")
    yield repo
    await repo.close()


class _FailingAdapter(_StubAdapter):
    def __init__(self, name: str, *, message: str = "HTTP 502 raw-upstream-canary") -> None:
        super().__init__(name)
        self._message = message

    async def search(self, request: SearchRequest) -> SearchResponse:
        raise ProviderOperationError(
            ProviderError(
                provider=self._name,
                code="http_error",
                message=self._message,
                retryable=False,
                status_code=502,
            )
        )


def _trace_id_of(response: object) -> str:
    header = response.headers["x-trace-id"]
    assert re.fullmatch(r"[0-9a-f]{32}", header) is not None
    return header


async def test_search_emits_trace_header_matching_detail_hierarchy(
    monkeypatch: pytest.MonkeyPatch,
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    # Use one Agent account for search and trace reads.
    await allow_full_trace_capture(repository)
    app = create_app([_StubAdapter("stubby")], repository=repository)

    with TestClient(app) as client:
        pair = register_and_login(client, temp_email("trace-search"))
        headers = raw_auth_headers(pair["access_token"])
        pid = str(
            (
                await _seed_bound_project(
                    repository, user_id=account_id_from_pair(pair), app=app, monkeypatch=monkeypatch
                )
            ).project_id
        )
        response = client.post(
            "/search", json={"project_id": pid, "query": "consensus algorithms"}, headers=headers
        )
        assert response.status_code == 200
        trace_id = _trace_id_of(response)
        detail = client.get(f"/api/v1/projects/{pid}/traces/{trace_id}", headers=headers).json()

    assert detail["trace_id"] == trace_id
    assert detail["operation"] == "search"
    assert detail["outcome"] == "success"
    assert detail["input"] == "consensus algorithms"
    assert detail["output"]["kind"] == "search_results"
    assert [item["title"] for item in detail["output"]["results"]] == ["stubby result"]
    spans = {span["name"]: span for span in detail["spans"]}
    assert set(spans) == {
        "POST /search",
        "polyweb.cache.lookup",
        "polyweb.backend",
        "polyweb.route",
        "polyweb.provider",
        "polyweb.results",
        "polyweb.response",
    }
    root = spans["POST /search"]
    backend = spans["polyweb.backend"]
    assert root["parent_span_id"] is None
    assert backend["parent_span_id"] == root["span_id"]
    assert spans["polyweb.route"]["parent_span_id"] == backend["span_id"]
    assert spans["polyweb.provider"]["parent_span_id"] == backend["span_id"]
    assert spans["polyweb.results"]["parent_span_id"] == backend["span_id"]
    assert spans["polyweb.response"]["parent_span_id"] == root["span_id"]
    assert spans["polyweb.provider"]["error"] is None
    events = spans["polyweb.provider"]["events"]
    response_event = next(e for e in events if e["name"] == "polyweb.provider.response")
    assert isinstance(response_event["attributes"]["results"], list)


async def test_fetch_route_mirrors_search_tracing(
    monkeypatch: pytest.MonkeyPatch,
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    # Use one Agent account for fetch and trace reads.
    await allow_full_trace_capture(repository)
    app = create_app([_StubAdapter("stubby")], repository=repository)

    with TestClient(app) as client:
        pair = register_and_login(client, temp_email("trace-fetch"))
        headers = raw_auth_headers(pair["access_token"])
        pid = str(
            (
                await _seed_bound_project(
                    repository, user_id=account_id_from_pair(pair), app=app, monkeypatch=monkeypatch
                )
            ).project_id
        )
        response = client.post(
            "/fetch", json={"project_id": pid, "url": "https://example.com/page"}, headers=headers
        )
        assert response.status_code == 200
        trace_id = _trace_id_of(response)
        detail = client.get(f"/api/v1/projects/{pid}/traces/{trace_id}", headers=headers).json()
        settings = client.put(
            f"/api/v1/projects/{pid}/settings",
            headers=headers,
            json={"expected_revision": 0, "trace": {"detail": "metadata"}},
        )
        assert settings.status_code == 200, settings.text
        metadata_response = client.post(
            "/fetch",
            json={"project_id": pid, "url": "https://example.com/page-metadata"},
            headers=headers,
        )
        assert metadata_response.status_code == 200
        metadata_id = _trace_id_of(metadata_response)
        metadata_detail = client.get(
            f"/api/v1/projects/{pid}/traces/{metadata_id}", headers=headers
        ).json()

    def provider_response(document: dict) -> dict:
        return next(
            event["attributes"]
            for span in document["spans"]
            for event in span["events"]
            if event["name"] == "polyweb.provider.response"
        )

    full_event = provider_response(detail)
    assert full_event["content_preview"] == "stubby content"
    assert full_event["content_truncated"] is False
    metadata_event = provider_response(metadata_detail)
    assert "content_preview" not in metadata_event
    assert "content_truncated" not in metadata_event
    assert metadata_event["content_length"] == len("stubby content")

    assert detail["operation"] == "fetch"
    assert detail["outcome"] == "success"
    assert detail["input"] == "https://example.com/page"
    assert detail["output"]["kind"] == "fetch_document"
    assert detail["output"]["content"] == "stubby content"
    assert detail["result_count"] == 1


class _CrashingAdapter(_StubAdapter):
    async def search(self, request: SearchRequest) -> SearchResponse:
        raise RuntimeError("unexpected adapter crash")


async def test_handled_provider_error_writes_error_trace_with_header(
    monkeypatch: pytest.MonkeyPatch,
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    # Use one Agent account for search and trace reads.
    await allow_full_trace_capture(repository)
    app = create_app([_FailingAdapter("flaky")], repository=repository)

    with TestClient(app, raise_server_exceptions=False) as client:
        pair = register_and_login(client, temp_email("trace-error"))
        headers = raw_auth_headers(pair["access_token"])
        pid = str(
            (
                await _seed_bound_project(
                    repository, user_id=account_id_from_pair(pair), app=app, monkeypatch=monkeypatch
                )
            ).project_id
        )
        response = client.post(
            "/search", json={"project_id": pid, "query": "consensus"}, headers=headers
        )
        assert response.status_code == 502
        trace_id = _trace_id_of(response)
        assert response.headers.get("x-request-id") == trace_id
        assert response.json() == {
            "detail": "HTTP 502 raw-upstream-canary",
            "provider": "flaky",
            "code": "http_error",
            "status_code": 502,
            "retryable": False,
            "retry_after_s": None,
            "billed": None,
            "request_id": trace_id,
        }
        items = client.get(f"/api/v1/projects/{pid}/traces", headers=headers).json()["items"]

    assert len(items) == 1
    assert items[0]["trace_id"] == trace_id
    assert items[0]["outcome"] == "error"
    assert items[0]["error"]["type"] == "http_error"

    with TestClient(app, raise_server_exceptions=False) as client:
        detail = client.get(
            f"/api/v1/projects/{pid}/traces/{items[0]['trace_id']}", headers=headers
        ).json()

    expected_msg = "Flaky upstream request failed (HTTP 502)"
    assert detail["error"] == {"type": "http_error", "message": expected_msg}
    spans_dump = str(detail["spans"])
    assert "raw-upstream-canary" not in spans_dump
    assert expected_msg in spans_dump
    # No fabricated results on a failed request.
    assert detail["output"] is None
    assert detail["result_count"] is None


async def test_unhandled_runtime_error_writes_error_trace_without_header(
    monkeypatch: pytest.MonkeyPatch,
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    """Truly unhandled exceptions still propagate above tracing without x-trace-id."""
    await allow_full_trace_capture(repository)
    app = create_app([_CrashingAdapter("broken")], repository=repository)

    with TestClient(app, raise_server_exceptions=False) as client:
        pair = register_and_login(client, temp_email("trace-crash"))
        headers = raw_auth_headers(pair["access_token"])
        pid = str(
            (
                await _seed_bound_project(
                    repository, user_id=account_id_from_pair(pair), app=app, monkeypatch=monkeypatch
                )
            ).project_id
        )
        response = client.post(
            "/search", json={"project_id": pid, "query": "consensus"}, headers=headers
        )
        assert response.status_code == 500
        assert "x-trace-id" not in response.headers
        items = client.get(f"/api/v1/projects/{pid}/traces", headers=headers).json()["items"]

    assert len(items) == 1
    assert items[0]["outcome"] == "error"


async def test_handled_routing_error_carries_header_and_error_outcome(
    monkeypatch: pytest.MonkeyPatch,
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    # Use one Agent account for search and trace reads.
    await allow_full_trace_capture(repository)
    app = create_app([], repository=repository)

    with TestClient(app) as client:
        pair = register_and_login(client, temp_email("trace-routing"))
        headers = raw_auth_headers(pair["access_token"])
        pid = str(
            (
                await _seed_bound_project(
                    repository, user_id=account_id_from_pair(pair), app=app, monkeypatch=monkeypatch
                )
            ).project_id
        )
        response = client.post(
            "/search", json={"project_id": pid, "query": "consensus"}, headers=headers
        )
        assert response.status_code == 503
        trace_id = _trace_id_of(response)
        detail = client.get(f"/api/v1/projects/{pid}/traces/{trace_id}", headers=headers).json()

    assert detail["outcome"] == "error"
    assert detail["output"] is None


# ---------------------------------------------------------------------------
# Provider access masks (Tester-owned for the mask contract).
# ---------------------------------------------------------------------------


class _CountingAdapter(_StubAdapter):
    def __init__(self, name: str, *, fetch: bool = True) -> None:
        super().__init__(name, fetch=fetch)
        self.search_calls = 0
        self.fetch_calls = 0

    async def search(self, request: SearchRequest) -> SearchResponse:
        self.search_calls += 1
        return await super().search(request)

    async def fetch(self, request: FetchRequest) -> FetchResponse:
        self.fetch_calls += 1
        return await super().fetch(request)


async def test_search_with_global_mask_off_returns_503_without_call(
    monkeypatch: pytest.MonkeyPatch,
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    adapter = _CountingAdapter("exa")
    await repository.set_runtime_setting(
        "provider.exa", {"config": {"enable_mask": 0, "support_mask": 7, "priority": 100}}
    )
    app = create_app([adapter], repository=repository)

    with TestClient(app) as client:
        pair = register_and_login(client, temp_email("rest-mask-off"))
        headers = raw_auth_headers(pair["access_token"])
        pid = str(
            (
                await _seed_bound_project(
                    repository, user_id=account_id_from_pair(pair), app=app, monkeypatch=monkeypatch
                )
            ).project_id
        )
        response = client.post(
            "/search", json={"project_id": pid, "query": "global off"}, headers=headers
        )

    assert response.status_code == 503
    body = response.json()
    assert body["code"] == "provider_disabled"
    assert body["retryable"] is False
    assert body["detail"] == "Exa is disabled globally in System Providers"
    assert adapter.search_calls == 0


async def test_fetch_with_fetch_bit_off_returns_503_without_call(
    monkeypatch: pytest.MonkeyPatch,
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    adapter = _CountingAdapter("exa")
    await repository.set_runtime_setting(
        "provider.exa", {"config": {"enable_mask": 3, "support_mask": 7, "priority": 100}}
    )
    app = create_app([adapter], repository=repository)

    with TestClient(app) as client:
        pair = register_and_login(client, temp_email("rest-fetch-off"))
        headers = raw_auth_headers(pair["access_token"])
        pid = str(
            (
                await _seed_bound_project(
                    repository, user_id=account_id_from_pair(pair), app=app, monkeypatch=monkeypatch
                )
            ).project_id
        )
        search = client.post(
            "/search", json={"project_id": pid, "query": "search on"}, headers=headers
        )
        fetch = client.post(
            "/fetch", json={"project_id": pid, "url": "https://example.com/page"}, headers=headers
        )

    assert search.status_code == 200
    assert fetch.status_code == 503
    assert adapter.search_calls == 1
    assert adapter.fetch_calls == 0


async def test_search_with_search_bit_off_blocks_search_keeps_fetch(
    monkeypatch: pytest.MonkeyPatch,
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    adapter = _CountingAdapter("exa")
    await repository.set_runtime_setting(
        "provider.exa", {"config": {"enable_mask": 5, "support_mask": 7, "priority": 100}}
    )
    app = create_app([adapter], repository=repository)

    with TestClient(app) as client:
        pair = register_and_login(client, temp_email("rest-search-off"))
        headers = raw_auth_headers(pair["access_token"])
        pid = str(
            (
                await _seed_bound_project(
                    repository, user_id=account_id_from_pair(pair), app=app, monkeypatch=monkeypatch
                )
            ).project_id
        )
        search = client.post(
            "/search", json={"project_id": pid, "query": "search off"}, headers=headers
        )
        fetch = client.post(
            "/fetch", json={"project_id": pid, "url": "https://example.com/page"}, headers=headers
        )

    assert search.status_code == 503
    assert fetch.status_code == 200
    assert adapter.search_calls == 0
    assert adapter.fetch_calls == 1


class _FailingFetchAdapter(_StubAdapter):
    def __init__(self, name: str, *, error: ProviderError) -> None:
        super().__init__(name)
        self._error = error

    async def fetch(self, request: FetchRequest) -> FetchResponse:
        raise ProviderOperationError(self._error)


async def test_fetch_endpoint_maps_bot_blocked_to_502(
    monkeypatch: pytest.MonkeyPatch,
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    adapter = _FailingFetchAdapter(
        "tinyfish",
        error=ProviderError(
            provider="tinyfish",
            code="bot_blocked",
            message="target site blocked automated bot access",
            status_code=403,
        ),
    )
    app = create_app([adapter], repository=repository)
    with TestClient(app) as client:
        pair = register_and_login(client, temp_email("rest-fetch-502"))
        headers = raw_auth_headers(pair["access_token"])
        pid = str(
            (
                await _seed_bound_project(
                    repository, user_id=account_id_from_pair(pair), app=app, monkeypatch=monkeypatch
                )
            ).project_id
        )
        resp = client.post(
            "/fetch",
            json={"project_id": pid, "url": "https://example.com/blocked"},
            headers=headers,
        )
    assert resp.status_code == 502
    data = resp.json()
    assert data["provider"] == "tinyfish"
    assert data["code"] == "bot_blocked"
    assert data["status_code"] == 403
    assert "target site blocked" in data["detail"]


async def test_fetch_endpoint_maps_rate_limited_to_429(
    monkeypatch: pytest.MonkeyPatch,
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    adapter = _FailingFetchAdapter(
        "tinyfish",
        error=ProviderError(
            provider="tinyfish",
            code="rate_limited",
            message="too many requests",
            status_code=429,
        ),
    )
    app = create_app([adapter], repository=repository)
    with TestClient(app) as client:
        pair = register_and_login(client, temp_email("rest-fetch-429"))
        headers = raw_auth_headers(pair["access_token"])
        pid = str(
            (
                await _seed_bound_project(
                    repository, user_id=account_id_from_pair(pair), app=app, monkeypatch=monkeypatch
                )
            ).project_id
        )
        resp = client.post(
            "/fetch", json={"project_id": pid, "url": "https://example.com/page"}, headers=headers
        )
    assert resp.status_code == 429
    data = resp.json()
    assert data["provider"] == "tinyfish"
    assert data["code"] == "rate_limited"
    assert data["status_code"] == 429


async def test_fetch_endpoint_maps_terminal_quota_to_402(
    monkeypatch: pytest.MonkeyPatch,
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    adapter = _FailingFetchAdapter(
        "tavily",
        error=ProviderError(
            provider="tavily",
            code="quota_exhausted",
            message="out of credits",
            status_code=402,
        ),
    )
    app = create_app([adapter], repository=repository)
    with TestClient(app) as client:
        pair = register_and_login(client, temp_email("rest-fetch-402"))
        headers = raw_auth_headers(pair["access_token"])
        pid = str(
            (
                await _seed_bound_project(
                    repository, user_id=account_id_from_pair(pair), app=app, monkeypatch=monkeypatch
                )
            ).project_id
        )
        resp = client.post(
            "/fetch", json={"project_id": pid, "url": "https://example.com/page"}, headers=headers
        )
    assert resp.status_code == 402
    data = resp.json()
    assert data["provider"] == "tavily"
    assert data["detail"] == "out of credits"


async def test_fetch_chained_fallback_succeeds_on_second_candidate(
    monkeypatch: pytest.MonkeyPatch,
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    await repository.set_runtime_setting("routing.policy", {"fallback_policy": "chained"})
    failing = _FailingFetchAdapter(
        "first",
        error=ProviderError(
            provider="first",
            code="bot_blocked",
            message="blocked",
            status_code=403,
        ),
    )
    succeeding = _StubAdapter("second")
    app = create_app([failing, succeeding], repository=repository)
    with TestClient(app) as client:
        pair = register_and_login(client, temp_email("rest-fetch-fallback"))
        headers = raw_auth_headers(pair["access_token"])
        pid = str(
            (
                await _seed_bound_project(
                    repository, user_id=account_id_from_pair(pair), app=app, monkeypatch=monkeypatch
                )
            ).project_id
        )
        resp = client.post(
            "/fetch",
            json={
                "project_id": pid,
                "url": "https://example.com/page",
                "routing": {"allow_fallback": True},
            },
            headers=headers,
        )
    assert resp.status_code == 200
    data = resp.json()
    assert data["provider"] == "second"
    assert data["document"]["content"] == "second content"
    assert [(item["provider"], item["status"]) for item in data["waterfall"]] == [
        ("first", "failed"),
        ("second", "success"),
    ]
    assert "blocked" in (data["waterfall"][0]["error"] or "")


class _FailingSearchAdapter(_StubAdapter):
    def __init__(self, name: str, *, error: ProviderError) -> None:
        super().__init__(name)
        self._error = error

    async def search(self, request: SearchRequest) -> SearchResponse:
        raise ProviderOperationError(self._error)


@pytest.mark.parametrize(
    ("provider", "code", "message", "upstream_status"),
    [
        ("brave", "bad_request", "offset is only supported by Brave Web Search", None),
        ("parallel", "bad_request", "Parallel /v1/search does not support extra_bundles", None),
        ("exa", "bad_request", "bad request", 400),
        ("brave", "http_error", "HTTP 422", 422),
    ],
)
async def test_search_endpoint_maps_invalid_caller_options_to_422(
    monkeypatch: pytest.MonkeyPatch,
    repository: SQLiteRepository,
    auth_secret: str,
    provider: str,
    code: str,
    message: str,
    upstream_status: int | None,
) -> None:
    """Caller option failures return structured JSON 422 rather than plain-text 500."""
    adapter = _FailingSearchAdapter(
        provider,
        error=ProviderError(
            provider=provider,
            code=code,
            message=message,
            retryable=False,
            status_code=upstream_status,
        ),
    )
    app = create_app([adapter], repository=repository)
    with TestClient(app, raise_server_exceptions=False) as client:
        pair = register_and_login(client, temp_email(f"rest-search-422-{provider}"))
        headers = raw_auth_headers(pair["access_token"])
        pid = str(
            (
                await _seed_bound_project(
                    repository, user_id=account_id_from_pair(pair), app=app, monkeypatch=monkeypatch
                )
            ).project_id
        )
        resp = client.post(
            "/search",
            json={"project_id": pid, "query": "invalid option probe"},
            headers=headers,
        )
    assert resp.status_code == 422
    assert resp.headers["content-type"].startswith("application/json")
    trace_id = _trace_id_of(resp)
    assert trace_id
    assert resp.headers.get("x-request-id") == trace_id
    assert resp.json() == {
        "detail": message,
        "provider": provider,
        "code": code,
        "status_code": upstream_status,
        "retryable": False,
        "retry_after_s": None,
        "billed": False,
        "request_id": trace_id,
    }
    health = await repository.latest_health(provider)
    assert health is None or health.status is not HealthStatus.DEGRADED


async def test_rest_rejects_empty_require_unsupported_provider_and_keenable_snippet_min(
    monkeypatch: pytest.MonkeyPatch,
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    """Routing and Keenable boundary violations return explicit 422s with zero adapter calls."""

    adapter = _StubAdapter("brave", fetch=False)
    app = create_app([adapter], repository=repository)
    with TestClient(app, raise_server_exceptions=False) as client:
        pair = register_and_login(client, temp_email("rest-routing-422"))
        headers = raw_auth_headers(pair["access_token"])
        pid = str(
            (
                await _seed_bound_project(
                    repository, user_id=account_id_from_pair(pair), app=app, monkeypatch=monkeypatch
                )
            ).project_id
        )
        empty_req = client.post(
            "/search",
            json={
                "project_id": pid,
                "query": "q",
                "routing": {"mode": "require", "providers": []},
            },
            headers=headers,
        )
        brave_fetch = client.post(
            "/fetch",
            json={
                "project_id": pid,
                "url": "https://example.com",
                "routing": {"mode": "require", "providers": ["brave"]},
            },
            headers=headers,
        )
        unknown_search = client.post(
            "/search",
            json={
                "project_id": pid,
                "query": "q",
                "routing": {"mode": "require", "providers": ["nonexistent"]},
            },
            headers=headers,
        )
        unknown_fetch = client.post(
            "/fetch",
            json={
                "project_id": pid,
                "url": "https://example.com",
                "routing": {"mode": "require", "providers": ["nonexistent"]},
            },
            headers=headers,
        )
        keenable_short = client.post(
            "/search",
            json={
                "project_id": pid,
                "query": "q",
                "providerOptions": {"keenable": {"snippet_max_length": 80}},
            },
            headers=headers,
        )

    assert empty_req.status_code == 422
    assert brave_fetch.status_code == 422
    assert "brave" in brave_fetch.text and "fetch" in brave_fetch.text
    assert unknown_search.status_code == 422
    assert "nonexistent" in unknown_search.json()["detail"]
    assert unknown_fetch.status_code == 422
    assert "nonexistent" in unknown_fetch.json()["detail"]
    assert keenable_short.status_code == 422
    assert "180" in keenable_short.text


@pytest.mark.parametrize(
    ("provider", "code", "message", "upstream_status", "expected_status"),
    [
        ("firecrawl", "http_error", "HTTP 503", 503, 503),
        ("firecrawl", "circuit_open", "circuit is open; operation not attempted", None, 503),
        ("tavily", "timeout_error", "request timed out", None, 504),
        ("firecrawl", "http_error", "HTTP 504", 504, 504),
        ("brave", "http_error", "HTTP 502", 502, 502),
        ("exa", "invalid_api_key", "invalid API key", 401, 502),
    ],
)
async def test_search_endpoint_maps_upstream_failures_to_structured_5xx(
    monkeypatch: pytest.MonkeyPatch,
    repository: SQLiteRepository,
    auth_secret: str,
    provider: str,
    code: str,
    message: str,
    upstream_status: int | None,
    expected_status: int,
) -> None:
    """Upstream provider failures map to structured JSON 502/503/504, distinct from caller 422."""
    adapter = _FailingSearchAdapter(
        provider,
        error=ProviderError(
            provider=provider,
            code=code,
            message=message,
            retryable=False,
            status_code=upstream_status,
        ),
    )
    app = create_app([adapter], repository=repository)
    with TestClient(app, raise_server_exceptions=False) as client:
        pair = register_and_login(client, temp_email(f"rest-search-{expected_status}-{provider}"))
        headers = raw_auth_headers(pair["access_token"])
        pid = str(
            (
                await _seed_bound_project(
                    repository, user_id=account_id_from_pair(pair), app=app, monkeypatch=monkeypatch
                )
            ).project_id
        )
        resp = client.post(
            "/search",
            json={"project_id": pid, "query": "upstream failure probe"},
            headers=headers,
        )
    assert resp.status_code == expected_status
    assert resp.headers["content-type"].startswith("application/json")
    trace_id = _trace_id_of(resp)
    assert trace_id
    assert resp.headers.get("x-request-id") == trace_id
    expected_billed = False if code in ("circuit_open", "invalid_api_key") else None
    assert resp.json() == {
        "detail": message,
        "provider": provider,
        "code": code,
        "status_code": upstream_status,
        "retryable": False,
        "retry_after_s": None,
        "billed": expected_billed,
        "request_id": trace_id,
    }


async def test_search_endpoint_preserves_402_and_429_mappings(
    monkeypatch: pytest.MonkeyPatch,
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    """Existing terminal 402 and upstream 429 (with Retry-After) mappings stay intact."""
    quota_adapter = _FailingSearchAdapter(
        "tavily",
        error=ProviderError(
            provider="tavily",
            code="quota_exhausted",
            message="Tavily is out of Credits. Wait until reset or upgrade.",
            retryable=False,
            status_code=402,
        ),
    )
    rate_adapter = _FailingSearchAdapter(
        "brave",
        error=ProviderError(
            provider="brave",
            code="rate_limited",
            message="rate limit exceeded",
            retryable=False,
            status_code=429,
            details={"retry_after_seconds": 7},
        ),
    )
    app = create_app([quota_adapter, rate_adapter], repository=repository)
    with TestClient(app, raise_server_exceptions=False) as client:
        pair = register_and_login(client, temp_email("rest-search-402-429"))
        headers = raw_auth_headers(pair["access_token"])
        pid = str(
            (
                await _seed_bound_project(
                    repository, user_id=account_id_from_pair(pair), app=app, monkeypatch=monkeypatch
                )
            ).project_id
        )
        resp_402 = client.post(
            "/search",
            json={
                "project_id": pid,
                "query": "quota probe",
                "routing": {"mode": "require", "providers": ["tavily"], "allow_fallback": False},
            },
            headers=headers,
        )
        resp_429 = client.post(
            "/search",
            json={
                "project_id": pid,
                "query": "rate probe",
                "routing": {"mode": "require", "providers": ["brave"], "allow_fallback": False},
            },
            headers=headers,
        )
    assert resp_402.status_code == 402
    tid_402 = _trace_id_of(resp_402)
    assert resp_402.json() == {
        "detail": "Tavily is out of Credits. Wait until reset or upgrade.",
        "provider": "tavily",
        "code": "quota_exhausted",
        "retryable": False,
        "retry_after_s": None,
        "billed": False,
        "request_id": tid_402,
    }
    assert resp_429.status_code == 429
    assert resp_429.headers.get("retry-after") == "7"
    tid_429 = _trace_id_of(resp_429)
    assert resp_429.json() == {
        "detail": "rate limit exceeded",
        "provider": "brave",
        "code": "rate_limited",
        "status_code": 429,
        "retryable": True,
        "retry_after_s": 7,
        "billed": False,
        "request_id": tid_429,
    }


async def test_unpinned_fallback_records_waterfall_and_preserves_provider_health(
    monkeypatch: pytest.MonkeyPatch,
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    """Unpinned Brave llm_context+offset falls back with visible waterfall and clean health."""
    import httpx
    from pydantic import SecretStr

    from polyweb.adapters.brave import BraveAdapter

    wire_calls = 0

    def _never_called(_: httpx.Request) -> httpx.Response:
        nonlocal wire_calls
        wire_calls += 1
        return httpx.Response(500)

    brave_client = httpx.AsyncClient(transport=httpx.MockTransport(_never_called))
    brave = BraveAdapter(brave_client, api_key=SecretStr("test-brave-key"))
    exa = _StubAdapter("exa")
    app = create_app([brave, exa], repository=repository)
    try:
        with TestClient(app) as client:
            pair = register_and_login(client, temp_email("rest-unpinned-waterfall"))
            headers = raw_auth_headers(pair["access_token"])
            pid = str(
                (
                    await _seed_bound_project(
                        repository,
                        user_id=account_id_from_pair(pair),
                        app=app,
                        monkeypatch=monkeypatch,
                    )
                ).project_id
            )
            resp = client.post(
                "/search",
                json={
                    "project_id": pid,
                    "query": "unpinned fallback",
                    "routing": {"mode": "prefer", "providers": ["brave"], "allow_fallback": True},
                    "provider_options": {"brave": {"search_type": "llm_context", "offset": 1}},
                },
                headers=headers,
            )
            trace_id = resp.headers["X-Trace-Id"]
            detail = client.get(f"/api/v1/projects/{pid}/traces/{trace_id}", headers=headers).json()
    finally:
        await brave_client.aclose()

    assert resp.status_code == 200
    assert wire_calls == 0
    data = resp.json()
    assert data["provider"] == "exa"
    assert [(item["provider"], item["status"]) for item in data["waterfall"]] == [
        ("brave", "failed"),
        ("exa", "success"),
    ]
    assert "offset" in (data["waterfall"][0]["error"] or "").lower()
    assert data["waterfall"][1]["results_count"] == len(data["results"])
    assert await repository.latest_health("brave") is None
    assert detail["outcome"] == "partial"
    provider_spans = [s for s in detail["spans"] if s["name"] == "polyweb.provider"]
    assert [(s["provider"], s["outcome"]) for s in provider_spans] == [
        ("brave", "error"),
        ("exa", "success"),
    ]
    assert not any(s["name"] == "polyweb.provider.http" for s in detail["spans"])
