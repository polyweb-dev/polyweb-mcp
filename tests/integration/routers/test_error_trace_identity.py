"""Error-trace identity: a failed request keeps its query text and provider.

Reproduces the user report where an error trace shows a blank query and a
blank provider while the provider request event still holds the query text.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from fastapi.testclient import TestClient
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import SecretStr

from polyweb.adapters.base import ProviderAdapter
from polyweb.configuration.config import get_settings
from polyweb.infrastructure.resilience import ProviderOperationError
from polyweb.mcp import server as mcp_server
from polyweb.models.contracts import (
    CostEstimate,
    FetchedDocument,
    FetchRequest,
    FetchResponse,
    HealthStatus,
    ProviderCapabilities,
    ProviderError,
    ProviderHealth,
    QuotaSnapshot,
    QuotaSource,
    SearchRequest,
    SearchResponse,
    SearchResult,
    UnitKind,
    UsageEvent,
    UsageOperation,
    UsageStatus,
)
from polyweb.models.execution_failures import ExecutionNotPermitted
from polyweb.models.provider_limits import LimitOperation, local_funds_denial
from polyweb.persistence.storage import SQLiteRepository
from polyweb.routers.api import create_app, limit_denial_response
from polyweb.services.execution_forward import ExecutionForwarder
from tests.fixtures.api_keys import issue_project_key, key_for_account
from tests.fixtures.auth import (
    account_id_from_pair,
    auth_service_for,
    raw_auth_headers,
    register_and_login,
    temp_email,
)
from tests.fixtures.execution import (
    allow_full_trace_capture,
    bound_credential_id,
    seed_app_bound_project,
)


@pytest.fixture
async def repository(tmp_path: Path) -> AsyncIterator[SQLiteRepository]:
    repo = await SQLiteRepository.open(tmp_path / "error-identity.db")
    yield repo
    await repo.close()


class _FailingAdapter(ProviderAdapter):
    """Offline adapter that raises a scripted failure or returns a scripted response."""

    def __init__(
        self,
        name: str,
        *,
        search_error: Exception | None = None,
        fetch_error: Exception | None = None,
        search_response: SearchResponse | None = None,
        fetch_response: FetchResponse | None = None,
        delay_s: float = 0.0,
        wait_for: asyncio.Event | None = None,
        signal_on_done: asyncio.Event | None = None,
        on_start: Callable[[], None] | None = None,
    ) -> None:
        self._name = name
        self._search_error = search_error
        self._fetch_error = fetch_error
        self._search_response = search_response
        self._fetch_response = fetch_response
        self._delay_s = delay_s
        self._wait_for = wait_for
        self._signal_on_done = signal_on_done
        self._on_start = on_start

    @property
    def name(self) -> str:
        return self._name

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            search=True,
            fetch=self._fetch_error is not None or self._fetch_response is not None,
            cost_estimate=True,
        )

    async def search(self, request: SearchRequest) -> SearchResponse:
        if self._on_start is not None:
            self._on_start()
        if self._wait_for is not None:
            await self._wait_for.wait()
        if self._delay_s > 0:
            await asyncio.sleep(self._delay_s)
        try:
            if self._search_response is not None:
                return self._search_response
            if self._search_error is not None:
                raise self._search_error
            raise RuntimeError(f"Provider {self.name} simulated failure")
        finally:
            if self._signal_on_done is not None:
                self._signal_on_done.set()

    async def fetch(self, request: FetchRequest) -> FetchResponse:
        if self._delay_s > 0:
            await asyncio.sleep(self._delay_s)
        if self._fetch_response is not None:
            return self._fetch_response
        if self._fetch_error is not None:
            raise self._fetch_error
        raise NotImplementedError

    async def estimate_cost(self, request: SearchRequest | FetchRequest) -> CostEstimate:
        return CostEstimate(provider=self.name, operation=UsageOperation.SEARCH, units=Decimal("0"))

    async def quota(self) -> QuotaSnapshot | None:
        return None

    async def health(self) -> ProviderHealth:
        return ProviderHealth(
            provider=self.name, status=HealthStatus.HEALTHY, checked_at=datetime.now(UTC)
        )


async def test_single_search_error_trace_keeps_query_and_provider(
    repository: SQLiteRepository, auth_secret: str, monkeypatch
) -> None:
    """An error trace records the query text and provider of the failed call."""
    await allow_full_trace_capture(repository)
    app = create_app([_FailingAdapter("doomed-provider")], repository=repository)

    with TestClient(app, raise_server_exceptions=False) as client:
        pair = register_and_login(client, temp_email("error-identity"))
        headers = raw_auth_headers(pair["access_token"])
        pid = str(
            (
                await seed_app_bound_project(
                    repository, user_id=account_id_from_pair(pair), app=app, monkeypatch=monkeypatch
                )
            ).project_id
        )
        response = client.post(
            "/search",
            json={
                "project_id": pid,
                "query": "Number of timezones around the world?",
                "routing": {"mode": "require", "providers": ["doomed-provider"]},
            },
            headers=headers,
        )
        assert response.status_code == 500
        listing = client.get(f"/api/v1/projects/{pid}/traces", headers=headers).json()
        rows = listing["items"] if isinstance(listing, dict) else listing
        assert len(rows) == 1
        trace_id = rows[0]["trace_id"]
        detail = client.get(f"/api/v1/projects/{pid}/traces/{trace_id}", headers=headers).json()

    assert detail["outcome"] == "error"
    roots = [span for span in detail["spans"] if span["parent_span_id"] is None]
    assert len(roots) == 1
    assert (
        detail["input"],
        roots[0]["provider"],
        rows[0]["provider"],
    ) == (
        "Number of timezones around the world?",
        "doomed-provider",
        "doomed-provider",
    )


async def test_error_traces_populate_provider_reason_billing_routing_and_filters(
    repository: SQLiteRepository, auth_secret: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REST pre-provider, budget, 402, metadata-only, and filter queries stay consistent."""
    await allow_full_trace_capture(repository)
    budget_err = local_funds_denial(
        "firecrawl", operation=LimitOperation.SEARCH, reasons=["budget_exhausted"]
    )
    quota_err = ProviderOperationError(
        ProviderError(provider="firecrawl", code="quota_exhausted", status_code=402, message="402")
    )
    app = create_app(
        [_FailingAdapter("firecrawl", search_error=budget_err, fetch_error=quota_err)],
        repository=repository,
    )
    fc_route = {"mode": "require", "providers": ["firecrawl"]}
    with TestClient(app, raise_server_exceptions=False) as client:
        pair = register_and_login(client, temp_email("err-full"))
        hdrs, owner = raw_auth_headers(pair["access_token"]), account_id_from_pair(pair)
        empty_pid = client.post("/api/v1/projects", headers=hdrs, json={"name": "empty"}).json()[
            "id"
        ]
        po = {
            "firecrawl": {
                "country": "US",
                "scrape_options": {
                    "formats": ["markdown"],
                    "headers": {"Authorization": "Bearer super-secret-hdr"},
                },
            }
        }
        r1 = client.post(
            "/search",
            headers=hdrs,
            json={
                "project_id": empty_pid,
                "query": "missing pool probe",
                "limit": 8,
                "routing": {**fc_route, "allow_fallback": False},
                "providerOptions": po,
            },
        )
        assert r1.status_code == 503
        row1 = client.get(f"/api/v1/projects/{empty_pid}/traces", headers=hdrs).json()["items"][0]
        det1 = client.get(
            f"/api/v1/projects/{empty_pid}/traces/{row1['trace_id']}", headers=hdrs
        ).json()
        expected_po = {"firecrawl": {"country": "US", "scrape_options": {"formats": ["markdown"]}}}
        assert (
            row1["provider"] == det1["provider"] == "firecrawl"
            and row1["request_id"] == row1["trace_id"]
        )
        assert row1["error"] == {
            "type": "provider_not_configured",
            "message": "No eligible Firecrawl pool is configured for this project",
        }
        assert (row1["billed"], row1["cost_usd"]) == (False, "0")
        assert (
            row1["routing"] == {**fc_route, "fallback": False}
            and row1["provider_options"] == expected_po
        )
        assert det1["input"] == "missing pool probe" and det1["request_options"] == {
            "limit": 8,
            "provider_options": expected_po,
        }
        assert "super-secret-hdr" not in str(det1)
        sent = det1["request"]
        assert (sent["project_id"], sent["query"], sent["limit"]) == (
            empty_pid,
            "missing pool probe",
            8,
        )
        assert sent["routing"] == {**fc_route, "allow_fallback": False}
        assert sent["provider_options"]["firecrawl"]["scrape_options"] == {
            "formats": ["markdown"],
            "headers": "[REDACTED]",
        }

        pid = str(
            (
                await seed_app_bound_project(
                    repository, user_id=owner, app=app, monkeypatch=monkeypatch
                )
            ).project_id
        )
        assert (
            client.post(
                "/search",
                headers=hdrs,
                json={"project_id": pid, "query": "budget probe", "routing": fc_route},
            ).status_code
            == 402
        )
        assert (
            client.post(
                "/fetch",
                headers=hdrs,
                json={
                    "project_id": pid,
                    "url": "https://example.com/probe-402",
                    "routing": fc_route,
                },
            ).status_code
            == 402
        )
        items = client.get(
            f"/api/v1/projects/{pid}/traces", params={"provider": "firecrawl"}, headers=hdrs
        ).json()["items"]
        assert (
            len(items) == 2
            and client.get(
                f"/api/v1/projects/{pid}/traces", params={"provider": "other"}, headers=hdrs
            ).json()["items"]
            == []
        )
        by_op = {i["operation"]: i for i in items}
        assert by_op["search"]["error"] == {
            "type": "budget_exhausted",
            "message": "Firecrawl budget exhausted; vendor call skipped",
        }
        assert by_op["fetch"]["error"] == {
            "type": "quota_exhausted",
            "message": "Firecrawl quota or credits exhausted (HTTP 402)",
        }
        fid = by_op["fetch"]["trace_id"]
        assert [
            i["trace_id"]
            for i in client.get(
                f"/api/v1/projects/{pid}/traces", params={"request_id": fid}, headers=hdrs
            ).json()["items"]
        ] == [fid]
        fdet = client.get(f"/api/v1/projects/{pid}/traces/{fid}", headers=hdrs).json()
        assert (fdet["input"], fdet["billed"], fdet["cost_usd"]) == (
            "https://example.com/probe-402",
            False,
            "0",
        )

        # Switch project to metadata-only: query/options stay absent in API and SQLite.
        assert (
            client.put(
                f"/api/v1/projects/{pid}/settings",
                headers=hdrs,
                json={"expected_revision": 0, "trace": {"detail": "metadata"}},
            ).status_code
            == 200
        )
        assert (
            client.post(
                "/search",
                headers=hdrs,
                json={
                    "project_id": pid,
                    "query": "PRIVATE_METADATA_QUERY",
                    "routing": fc_route,
                    "providerOptions": {"firecrawl": {"country": "US"}},
                },
            ).status_code
            == 402
        )
        mrow = client.get(f"/api/v1/projects/{pid}/traces", headers=hdrs).json()["items"][0]
        mdet = client.get(f"/api/v1/projects/{pid}/traces/{mrow['trace_id']}", headers=hdrs).json()
    assert (mrow["provider"], mrow["billed"], mrow["cost_usd"]) == ("firecrawl", False, "0")
    assert mrow["routing"] == {**fc_route, "fallback": True}
    assert (
        mrow["provider_options"] is None
        and mdet["input"] is None
        and mdet["request_options"] is None
        and mdet["request"] is None
    )
    with sqlite3.connect(repository.database_path) as con:
        dump = str(
            con.execute(
                "SELECT input_text, attributes_json FROM trace_spans WHERE trace_id = ?",
                (mrow["trace_id"],),
            ).fetchall()
        )
    assert "PRIVATE_METADATA_QUERY" not in dump and "provider_options" not in dump


async def test_mcp_error_traces_direct_and_forwarded_populate_provider_reason_billing_and_input(
    repository: SQLiteRepository, auth_secret: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Direct and forwarded MCP errors record provider, stable code+reason, billing, and input."""
    await allow_full_trace_capture(repository)
    key = await issue_project_key(repository, prefix="err-mcp")
    fc_route = {"mode": "require", "providers": ["firecrawl"]}
    direct = mcp_server.create_server(
        [],
        repository=repository,
        auth_service=auth_service_for(repository),
        stdio_token=SecretStr(key.raw),
    )
    try:
        with pytest.raises(ToolError):
            await direct.call_tool(
                "search",
                {
                    "request": {
                        "project_id": str(key.project_id),
                        "query": "mcp missing pool",
                        "routing": fc_route,
                    }
                },
            )
    finally:
        await mcp_server.shutdown_injected_observability(direct)

    wire = limit_denial_response(
        local_funds_denial(
            "firecrawl", operation=LimitOperation.SEARCH, reasons=["budget_exhausted"]
        )
    )
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                wire.status_code, content=wire.body, headers={"content-type": "application/json"}
            )
        ),
        base_url="http://polyweb.test",
    )
    fwd = ExecutionForwarder(base_url="http://polyweb.test", client=client, timeout_seconds=5.0)
    monkeypatch.setenv("POLYWEB_EXECUTION_AUTHORITY_URL", "http://polyweb.test")
    get_settings.cache_clear()
    monkeypatch.setattr(mcp_server, "ExecutionForwarder", lambda *a, **kw: fwd)
    forwarded = mcp_server.create_server(
        [],
        repository=repository,
        auth_service=auth_service_for(repository),
        stdio_token=SecretStr(key.raw),
    )
    try:
        with pytest.raises(ToolError):
            await forwarded.call_tool(
                "search",
                {
                    "request": {
                        "project_id": str(key.project_id),
                        "query": "mcp forwarded budget",
                        "limit": 8,
                        "routing": fc_route,
                    }
                },
            )
    finally:
        await mcp_server.shutdown_injected_observability(forwarded)
        await client.aclose()
        monkeypatch.delenv("POLYWEB_EXECUTION_AUTHORITY_URL", raising=False)
        get_settings.cache_clear()

    by_type = {
        s.error.type: s
        for s in await repository.list_project_trace_summaries(project_id=key.project_id)
        if s.error is not None
    }
    assert set(by_type) == {"provider_not_configured", "budget_exhausted"}
    assert (
        by_type["provider_not_configured"].error.message
        == "No eligible Firecrawl pool is configured for this project"
    )
    assert (
        by_type["budget_exhausted"].error.message
        == "Firecrawl budget exhausted; vendor call skipped"
    )
    for code, expected_input in (
        ("provider_not_configured", "mcp missing pool"),
        ("budget_exhausted", "mcp forwarded budget"),
    ):
        s = by_type[code]
        assert (s.provider, s.billed, s.cost_usd, s.request_id) == (
            "firecrawl",
            False,
            "0",
            s.trace_id,
        )
        det = await repository.get_project_trace(s.trace_id, project_id=key.project_id)
        assert det is not None and det.input == expected_input
    fwd_det = await repository.get_project_trace(
        by_type["budget_exhausted"].trace_id, project_id=key.project_id
    )
    assert fwd_det is not None and fwd_det.request_options == {"limit": 8}


async def test_zdr_enforced_across_full_traces_success_failure_and_firecrawl_options(
    repository: SQLiteRepository, auth_secret: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under trace.detail=full, ZDR (top-level or Firecrawl) never leaks payload or events."""
    await allow_full_trace_capture(repository)
    ok_doc = FetchResponse(
        provider="firecrawl",
        document=FetchedDocument(
            url="https://secret-zdr.test/ok",
            title="ZDR_SECRET_TITLE",
            content="ZDR_SECRET_BODY",
            fetched_at=datetime.now(UTC),
        ),
    )
    err_502 = ProviderOperationError(
        ProviderError(provider="firecrawl", code="http_error", status_code=502, message="502")
    )
    ok_adp = _FailingAdapter("firecrawl", fetch_response=ok_doc, search_error=err_502)
    fail_adp = _FailingAdapter("exa", fetch_error=err_502, search_error=err_502)
    app = create_app([ok_adp, fail_adp], repository=repository)
    with TestClient(app, raise_server_exceptions=False) as client:
        pair = register_and_login(client, temp_email("zdr-full"))
        hdrs, owner = raw_auth_headers(pair["access_token"]), account_id_from_pair(pair)
        pid = str(
            (
                await seed_app_bound_project(
                    repository, user_id=owner, app=app, monkeypatch=monkeypatch
                )
            ).project_id
        )
        r_ok = client.post(
            "/fetch",
            headers=hdrs,
            json={
                "project_id": pid,
                "url": "https://secret-zdr.test/ok",
                "zero_data_retention": True,
                "routing": {"mode": "require", "providers": ["firecrawl"]},
                "providerOptions": {"firecrawl": {"only_main_content": True}},
            },
        )
        r_fail = client.post(
            "/fetch",
            headers=hdrs,
            json={
                "project_id": pid,
                "url": "https://secret-zdr.test/fail",
                "zero_data_retention": True,
                "routing": {"mode": "require", "providers": ["exa"]},
            },
        )
        r_fc_f = client.post(
            "/fetch",
            headers=hdrs,
            json={
                "project_id": pid,
                "url": "https://secret-fc-zdr.test/doc",
                "routing": {"mode": "require", "providers": ["exa"]},
                "providerOptions": {"firecrawl": {"zero_data_retention": True}},
            },
        )
        r_fc_s = client.post(
            "/search",
            headers=hdrs,
            json={
                "project_id": pid,
                "query": "SECRET_FC_ZDR_QUERY",
                "routing": {"mode": "require", "providers": ["firecrawl"]},
                "providerOptions": {"firecrawl": {"enterprise": ["zdr"]}},
            },
        )
        assert (r_ok.status_code, r_fail.status_code, r_fc_f.status_code, r_fc_s.status_code) == (
            200,
            502,
            502,
            502,
        )
        details = [
            client.get(
                f"/api/v1/projects/{pid}/traces/{r.headers['x-trace-id']}", headers=hdrs
            ).json()
            for r in (r_ok, r_fail, r_fc_f, r_fc_s)
        ]
    for det in details:
        assert det["input"] is None and det["output"] is None
        assert det["provider_options"] is None and det["request_options"] is None
        assert det["request"] is None
        for sp in det["spans"]:
            for ev in sp["events"]:
                assert "url" not in ev["attributes"] and "query" not in ev["attributes"]
    assert all((d["billed"], d["cost_usd"]) == (None, None) for d in details[1:])
    with sqlite3.connect(repository.database_path) as con:
        dump = str(
            con.execute(
                "SELECT input_text, output_json, attributes_json, events_json FROM trace_spans"
            ).fetchall()
        )
    for secret in (
        "secret-zdr.test",
        "secret-fc-zdr.test",
        "ZDR_SECRET_BODY",
        "SECRET_FC_ZDR_QUERY",
    ):
        assert secret not in dump

    # MCP boundary also downgrades ZDR requests to metadata-only under trace.detail=full.
    mcp_key = await issue_project_key(repository, prefix="zdr-mcp")
    mcp_srv = mcp_server.create_server(
        [ok_adp],
        repository=repository,
        auth_service=auth_service_for(repository),
        stdio_token=SecretStr(mcp_key.raw),
    )
    try:
        with pytest.raises(ToolError):
            await mcp_srv.call_tool(
                "fetch",
                {
                    "request": {
                        "project_id": str(mcp_key.project_id),
                        "url": "https://secret-mcp-zdr.test/page",
                        "zero_data_retention": True,
                        "routing": {"mode": "require", "providers": ["firecrawl"]},
                    }
                },
            )
    finally:
        await mcp_server.shutdown_injected_observability(mcp_srv)
    with sqlite3.connect(repository.database_path) as con:
        mcp_dump = str(
            con.execute(
                "SELECT input_text, output_json, attributes_json, events_json FROM trace_spans "
                "WHERE project_id = ?",
                (str(mcp_key.project_id),),
            ).fetchall()
        )
    assert "secret-mcp-zdr.test" not in mcp_dump


async def test_failover_fanout_deadline_partial_pricing_and_mcp_preservation(
    repository: SQLiteRepository, auth_secret: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify failover, fan-out billing, MCP preservation, partial pricing, and deadline races."""
    await allow_full_trace_capture(repository)
    now = datetime.now(UTC)
    err_502 = ProviderOperationError(
        ProviderError(provider="exa", code="http_error", status_code=502, message="502")
    )
    err_chg = ProviderOperationError(
        ProviderError(
            provider="exa",
            code="fetch_failed",
            message="post-charge",
            details={"actual_usd": "0.002"},
        )
    )
    err_402 = ProviderOperationError(
        ProviderError(provider="firecrawl", code="quota_exhausted", status_code=402, message="402")
    )
    err_429 = ProviderOperationError(
        ProviderError(provider="tavily", code="rate_limited", status_code=429, message="429")
    )
    err_budget = local_funds_denial(
        "firecrawl", operation=LimitOperation.SEARCH, reasons=["budget_exhausted"]
    )
    err_fetch_budget = local_funds_denial(
        "firecrawl", operation=LimitOperation.FETCH, reasons=["budget_exhausted"]
    )

    # 1. Multi-leg failover (502 -> 402 = uncertain), fan-out 502+429 (REST + standalone MCP).
    adapters1 = [
        _FailingAdapter("exa", search_error=err_502),
        _FailingAdapter("firecrawl", search_error=err_402),
        _FailingAdapter("tavily", search_error=err_429),
    ]
    app1 = create_app(adapters1, repository=repository)
    with TestClient(app1, raise_server_exceptions=False) as client:
        pair = register_and_login(client, temp_email("failover-mix"))
        hdrs, owner = raw_auth_headers(pair["access_token"]), account_id_from_pair(pair)
        pid = str(
            (
                await seed_app_bound_project(
                    repository, user_id=owner, app=app1, monkeypatch=monkeypatch
                )
            ).project_id
        )
        r_chain = client.post(
            "/search",
            headers=hdrs,
            json={
                "project_id": pid,
                "query": "failover uncertain",
                "routing": {"mode": "require", "providers": ["exa", "firecrawl"]},
            },
        )
        assert r_chain.status_code == 402
        d_chain = client.get(
            f"/api/v1/projects/{pid}/traces/{r_chain.headers['x-trace-id']}", headers=hdrs
        ).json()
        assert (d_chain["provider"], d_chain["billed"], d_chain["cost_usd"]) == (
            "firecrawl",
            None,
            None,
        )
        assert d_chain["error"] == {
            "type": "quota_exhausted",
            "message": "Firecrawl quota or credits exhausted (HTTP 402)",
        }

        r_fo = client.post(
            "/search",
            headers=hdrs,
            json={
                "project_id": pid,
                "query": "fanout uncertain",
                "routing": {"mode": "fanout", "providers": ["exa", "tavily"]},
            },
        )
        assert r_fo.status_code == 500
        d_fo = client.get(
            f"/api/v1/projects/{pid}/traces/{r_fo.headers['x-trace-id']}", headers=hdrs
        ).json()
        assert (d_fo["provider"], d_fo["billed"], d_fo["cost_usd"]) == ("aggregated", None, None)

        # Standalone MCP fan-out preserves aggregated provider + uncertain billing.
        key = await key_for_account(repository, owner, UUID(pid), prefix="fo-mcp")
        srv = mcp_server.create_server(
            adapters1,
            repository=repository,
            auth_service=auth_service_for(repository),
            stdio_token=SecretStr(key.raw),
        )
        try:
            with pytest.raises(ToolError):
                await srv.call_tool(
                    "search",
                    {
                        "request": {
                            "project_id": pid,
                            "query": "mcp fanout uncertain",
                            "routing": {"mode": "fanout", "providers": ["exa", "tavily"]},
                        }
                    },
                )
        finally:
            await mcp_server.shutdown_injected_observability(srv)
        mcp_row = client.get(f"/api/v1/projects/{pid}/traces", headers=hdrs).json()["items"][0]
        assert (mcp_row["provider"], mcp_row["billed"], mcp_row["cost_usd"]) == (
            "aggregated",
            None,
            None,
        )
        assert mcp_row["error"]["type"] == "all_providers_failed"

    # 2. Failover post-charge (actual_usd=0.002 -> unbilled budget), all-unbilled + post-charged
    #    fan-out, and auto-routed provider-specific reason preservation.
    app2 = create_app(
        [
            _FailingAdapter("exa", search_error=err_chg),
            _FailingAdapter("firecrawl", search_error=err_budget, fetch_error=err_fetch_budget),
            _FailingAdapter("tavily", search_error=err_429),
        ],
        repository=repository,
    )
    with TestClient(app2, raise_server_exceptions=False) as client:
        pair = register_and_login(client, temp_email("failover-chg"))
        hdrs, owner = raw_auth_headers(pair["access_token"]), account_id_from_pair(pair)
        pid2 = str(
            (
                await seed_app_bound_project(
                    repository, user_id=owner, app=app2, monkeypatch=monkeypatch
                )
            ).project_id
        )
        r_chg = client.post(
            "/search",
            headers=hdrs,
            json={
                "project_id": pid2,
                "query": "failover charged",
                "routing": {"mode": "require", "providers": ["exa", "firecrawl"]},
            },
        )
        r_auto = client.post(
            "/fetch",
            headers=hdrs,
            json={"project_id": pid2, "url": "https://example.com/auto-budget"},
        )
        r_fo_unbilled = client.post(
            "/search",
            headers=hdrs,
            json={
                "project_id": pid2,
                "query": "fanout unbilled",
                "routing": {"mode": "fanout", "providers": ["firecrawl", "tavily"]},
            },
        )
        r_fo_chg = client.post(
            "/search",
            headers=hdrs,
            json={
                "project_id": pid2,
                "query": "fanout charged",
                "routing": {"mode": "fanout", "providers": ["exa", "firecrawl"]},
            },
        )
        assert (
            r_chg.status_code,
            r_auto.status_code,
            r_fo_unbilled.status_code,
            r_fo_chg.status_code,
        ) == (402, 402, 500, 500)
        d_chg, d_auto, d_fo_u, d_fo_c = [
            client.get(
                f"/api/v1/projects/{pid2}/traces/{r.headers['x-trace-id']}", headers=hdrs
            ).json()
            for r in (r_chg, r_auto, r_fo_unbilled, r_fo_chg)
        ]
        assert (d_chg["provider"], d_chg["billed"], d_chg["cost_usd"]) == (
            "firecrawl",
            True,
            "0.002",
        )
        assert (d_auto["provider"], d_auto["billed"], d_auto["cost_usd"]) == (
            "firecrawl",
            False,
            "0",
        )
        assert d_auto["error"] == {
            "type": "budget_exhausted",
            "message": "Firecrawl budget exhausted; vendor call skipped",
        }
        assert (d_fo_u["provider"], d_fo_u["billed"], d_fo_u["cost_usd"]) == (
            "aggregated",
            False,
            "0",
        )
        assert (d_fo_c["provider"], d_fo_c["billed"], d_fo_c["cost_usd"]) == (
            "aggregated",
            True,
            "0.002",
        )

    # 3. Partial fan-out pricing (Leg 1 $0.01, Leg 2 unpriced) + outer deadline race.
    priced_resp = SearchResponse(
        query="partial pricing",
        provider="priced-a",
        results=[SearchResult(title="A", url="https://a.test/1", snippet="a")],
        total_results=1,
        usage=UsageEvent(
            provider="priced-a",
            operation=UsageOperation.SEARCH,
            units=Decimal("0.01"),
            unit_kind=UnitKind.USD,
            display_unit="USD",
            observed_at=now,
            status=UsageStatus.SUCCESS,
        ),
    )
    unpriced_resp = SearchResponse(
        query="partial pricing",
        provider="unpriced-b",
        results=[SearchResult(title="B", url="https://b.test/1", snippet="b")],
        total_results=1,
    )
    active_timeouts: list[asyncio.Timeout] = []
    real_timeout = asyncio.timeout

    def _track_timeout(delay: float | None) -> asyncio.Timeout:
        cm = real_timeout(delay)
        active_timeouts.append(cm)
        return cm

    app3 = create_app(
        [
            _FailingAdapter("priced-a", search_response=priced_resp),
            _FailingAdapter("unpriced-b", search_response=unpriced_resp),
            _FailingAdapter(
                "slow-c",
                search_response=unpriced_resp,
                delay_s=30.0,
                on_start=lambda: active_timeouts[0].reschedule(0) if active_timeouts else None,
            ),
        ],
        repository=repository,
    )
    with TestClient(app3, raise_server_exceptions=False) as client:
        pair = register_and_login(client, temp_email("partial-dl"))
        hdrs, owner = raw_auth_headers(pair["access_token"]), account_id_from_pair(pair)
        pid3 = str(
            (
                await seed_app_bound_project(
                    repository, user_id=owner, app=app3, monkeypatch=monkeypatch
                )
            ).project_id
        )
        r_part = client.post(
            "/search",
            headers=hdrs,
            json={
                "project_id": pid3,
                "query": "partial pricing",
                "routing": {"mode": "fanout", "providers": ["priced-a", "unpriced-b"]},
            },
        )
        assert r_part.status_code == 200
        d_part = client.get(
            f"/api/v1/projects/{pid3}/traces/{r_part.headers['x-trace-id']}", headers=hdrs
        ).json()
        assert (d_part["outcome"], d_part["billed"], d_part["cost_usd"]) == ("success", True, None)

        active_timeouts.clear()
        with monkeypatch.context() as mp:
            mp.setattr(asyncio, "timeout", _track_timeout)
            r_dl = client.post(
                "/search",
                headers={**hdrs, "x-polyweb-deadline-ms": str(int(time.time() * 1000) + 10_000)},
                json={
                    "project_id": pid3,
                    "query": "outer deadline race",
                    "routing": {"mode": "require", "providers": ["slow-c"]},
                },
            )
        assert r_dl.status_code == 429
        d_dl = client.get(
            f"/api/v1/projects/{pid3}/traces/{r_dl.headers['x-trace-id']}", headers=hdrs
        ).json()
        assert d_dl["error"]["type"] == "queue_expired"
        assert (d_dl["billed"], d_dl["cost_usd"]) == (None, None)

        r_pre = client.post(
            "/search",
            headers={**hdrs, "x-polyweb-deadline-ms": str(int(time.time() * 1000) - 1000)},
            json={
                "project_id": pid3,
                "query": "pre-dispatch deadline",
                "routing": {"mode": "require", "providers": ["slow-c"]},
            },
        )
        assert r_pre.status_code == 429
        d_pre = client.get(
            f"/api/v1/projects/{pid3}/traces/{r_pre.headers['x-trace-id']}", headers=hdrs
        ).json()
        assert (d_pre["error"]["type"], d_pre["billed"], d_pre["cost_usd"]) == (
            "queue_expired",
            False,
            "0",
        )

    # 4. Escaping fan-out failures (terminal 402 & ExecutionNotPermitted) aggregate sibling billing.
    exa_paid = priced_resp.model_copy(
        update={
            "provider": "exa",
            "usage": priced_resp.usage.model_copy(update={"provider": "exa"})
            if priced_resp.usage
            else None,
        }
    )
    exa_done = asyncio.Event()
    adapters4 = [
        _FailingAdapter("exa", search_error=err_502),
        _FailingAdapter("firecrawl", search_error=err_402),
    ]
    app4 = create_app(adapters4, repository=repository)
    with TestClient(app4, raise_server_exceptions=False) as client:
        pair = register_and_login(client, temp_email("fanout-escape-502"))
        hdrs, owner = raw_auth_headers(pair["access_token"]), account_id_from_pair(pair)
        pid4 = str(
            (
                await seed_app_bound_project(
                    repository, user_id=owner, app=app4, monkeypatch=monkeypatch
                )
            ).project_id
        )
        r_esc = client.post(
            "/search",
            headers=hdrs,
            json={
                "project_id": pid4,
                "query": "fanout escape 502 and 402",
                "routing": {"mode": "fanout", "providers": ["exa", "firecrawl"]},
            },
        )
        assert r_esc.status_code == 402
        tid = r_esc.headers["x-trace-id"]
        row_esc = client.get(
            f"/api/v1/projects/{pid4}/traces", params={"request_id": tid}, headers=hdrs
        ).json()["items"][0]
        det_esc = client.get(f"/api/v1/projects/{pid4}/traces/{tid}", headers=hdrs).json()
        for view in (row_esc, det_esc):
            assert view["provider"] == "firecrawl"
            assert view["error"] == {
                "type": "quota_exhausted",
                "message": "Firecrawl quota or credits exhausted (HTTP 402)",
            }
            assert view["routing"] == {
                "mode": "fanout",
                "providers": ["exa", "firecrawl"],
                "fallback": True,
            }
            assert (view["billed"], view["cost_usd"]) == (None, None)
        assert det_esc["input"] == "fanout escape 502 and 402"

    err_serper_402 = ProviderOperationError(
        ProviderError(provider="serper", code="quota_exhausted", status_code=402, message="402")
    )
    err_tavily_402 = ProviderOperationError(
        ProviderError(provider="tavily", code="quota_exhausted", status_code=402, message="402")
    )
    adapters5 = [
        _FailingAdapter("exa", search_response=exa_paid, signal_on_done=exa_done),
        _FailingAdapter("firecrawl", search_error=err_402, wait_for=exa_done, delay_s=0.05),
        _FailingAdapter("serper", search_error=err_serper_402, wait_for=exa_done, delay_s=0.05),
        _FailingAdapter("tavily", search_error=err_tavily_402, wait_for=exa_done, delay_s=0.05),
        _FailingAdapter(
            "brave",
            search_error=ExecutionNotPermitted("revoked"),
            wait_for=exa_done,
            delay_s=0.05,
        ),
        _FailingAdapter("slow-c", search_response=unpriced_resp, delay_s=5.0),
    ]
    app5 = create_app(adapters5, repository=repository)
    with TestClient(app5, raise_server_exceptions=False) as client:
        pair = register_and_login(client, temp_email("fanout-escape-paid"))
        hdrs, owner = raw_auth_headers(pair["access_token"]), account_id_from_pair(pair)
        pid5 = str(
            (
                await seed_app_bound_project(
                    repository, user_id=owner, app=app5, monkeypatch=monkeypatch
                )
            ).project_id
        )
        r_paid_402 = client.post(
            "/search",
            headers=hdrs,
            json={
                "project_id": pid5,
                "query": "fanout paid then 402",
                "routing": {"mode": "fanout", "providers": ["exa", "firecrawl"]},
            },
        )
        assert r_paid_402.status_code == 402
        d_paid_402 = client.get(
            f"/api/v1/projects/{pid5}/traces/{r_paid_402.headers['x-trace-id']}", headers=hdrs
        ).json()
        assert (
            d_paid_402["provider"],
            d_paid_402["error"]["type"],
            d_paid_402["billed"],
            d_paid_402["cost_usd"],
        ) == ("firecrawl", "quota_exhausted", True, "0.01")

        exa_done.clear()
        r_paid_cancel = client.post(
            "/search",
            headers=hdrs,
            json={
                "project_id": pid5,
                "query": "fanout paid plus cancelled plus 402",
                "routing": {"mode": "fanout", "providers": ["exa", "slow-c", "serper"]},
            },
        )
        assert r_paid_cancel.status_code == 402
        d_paid_cancel = client.get(
            f"/api/v1/projects/{pid5}/traces/{r_paid_cancel.headers['x-trace-id']}", headers=hdrs
        ).json()
        assert (d_paid_cancel["provider"], d_paid_cancel["billed"], d_paid_cancel["cost_usd"]) == (
            "serper",
            True,
            None,
        )

        exa_done.clear()
        r_paid_403 = client.post(
            "/search",
            headers=hdrs,
            json={
                "project_id": pid5,
                "query": "fanout paid then revoked",
                "routing": {"mode": "fanout", "providers": ["exa", "brave"]},
            },
        )
        assert r_paid_403.status_code == 403
        d_paid_403 = client.get(
            f"/api/v1/projects/{pid5}/traces/{r_paid_403.headers['x-trace-id']}", headers=hdrs
        ).json()
        assert (
            d_paid_403["provider"],
            d_paid_403["error"]["type"],
            d_paid_403["billed"],
            d_paid_403["cost_usd"],
        ) == ("aggregated", "not_permitted", True, "0.01")

        # Standalone MCP fan-out (exa succeeds $0.01 + tavily terminal 402) preserves billed=True.
        exa_done.clear()
        mcp_key5 = await key_for_account(repository, owner, UUID(pid5), prefix="fo-paid-402")
        srv5 = mcp_server.create_server(
            adapters5,
            repository=repository,
            auth_service=auth_service_for(repository),
            stdio_token=SecretStr(mcp_key5.raw),
        )
        try:
            with pytest.raises(ToolError):
                await srv5.call_tool(
                    "search",
                    {
                        "request": {
                            "project_id": pid5,
                            "query": "mcp fanout paid then 402",
                            "routing": {"mode": "fanout", "providers": ["exa", "tavily"]},
                        }
                    },
                )
        finally:
            await mcp_server.shutdown_injected_observability(srv5)
        mcp_paid_row = client.get(f"/api/v1/projects/{pid5}/traces", headers=hdrs).json()["items"][
            0
        ]
        assert (
            mcp_paid_row["provider"],
            mcp_paid_row["error"]["type"],
            mcp_paid_row["billed"],
            mcp_paid_row["cost_usd"],
        ) == ("tavily", "quota_exhausted", True, "0.01")

        # Observed-402 pre-dispatch local denial: require + mixed escaping fanout.
        tav_cred = await bound_credential_id(repository, project_id=UUID(pid5), provider="tavily")
        await repository.record_quota(
            QuotaSnapshot(
                provider="tavily",
                source=QuotaSource.OBSERVED,
                remaining=Decimal("0"),
                limit=Decimal("1000"),
                observed_at=now,
                metadata={"exhaustion": True, "exhaustion_status": 402, "vendor_402": True},
            ),
            credential_id=tav_cred,
        )
        r_obs402 = client.post(
            "/search",
            headers=hdrs,
            json={
                "project_id": pid5,
                "query": "observed 402 require local denial",
                "routing": {"mode": "require", "providers": ["tavily"]},
            },
        )
        assert r_obs402.status_code == 402
        d_obs402 = client.get(
            f"/api/v1/projects/{pid5}/traces/{r_obs402.headers['x-trace-id']}", headers=hdrs
        ).json()
        assert (
            d_obs402["provider"],
            d_obs402["error"]["type"],
            d_obs402["billed"],
            d_obs402["cost_usd"],
        ) == ("tavily", "budget_exhausted", False, "0")

        exa_done.set()
        r_mix403 = client.post(
            "/search",
            headers=hdrs,
            json={
                "project_id": pid5,
                "query": "observed 402 pre-denied plus escaping 403",
                "routing": {"mode": "fanout", "providers": ["tavily", "brave"]},
            },
        )
        assert r_mix403.status_code == 403
        d_mix403 = client.get(
            f"/api/v1/projects/{pid5}/traces/{r_mix403.headers['x-trace-id']}", headers=hdrs
        ).json()
        assert (
            d_mix403["provider"],
            d_mix403["error"]["type"],
            d_mix403["billed"],
            d_mix403["cost_usd"],
        ) == ("aggregated", "not_permitted", False, "0")


async def test_response_usage_correlation_latency_budget_context_and_mcp_parity(
    repository: SQLiteRepository, auth_secret: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """POLYWEBMCP-83a: usage.request_id/latency_ms, vendor_request_id, budget 402 & MCP parity."""
    import json

    from polyweb.models.contracts import (
        SearchResponse,
        SearchResult,
        UnitKind,
        UsageEvent,
        UsageOperation,
    )
    from polyweb.models.credentials import CredentialOwnerScope
    from polyweb.models.projects import DEFAULT_INSTALLATION_ACCOUNT_ID
    from polyweb.persistence.credentials import CredentialRepository
    from polyweb.persistence.key_pools import KeyPoolRepository, KeyPoolValues
    from polyweb.services.credentials import credential_secret_slot
    from polyweb.services.pool_materializer import materialize_pools
    from tests.fixtures.execution import seed_execution_project

    now = datetime.now(UTC)
    tav_ok = SearchResponse(
        query="vendor id probe",
        provider="tavily",
        results=[SearchResult(title="T", url="https://example.com/t", snippet="s")],
        usage=UsageEvent(
            provider="tavily",
            operation=UsageOperation.SEARCH,
            units=Decimal("1"),
            unit_kind=UnitKind.CREDIT,
            observed_at=now,
            request_id="vendor-tav-999",
        ),
    )
    brave_ok = SearchResponse(
        query="vendor id probe",
        provider="brave",
        results=[SearchResult(title="B", url="https://example.com/b", snippet="s")],
    )
    fc_err = ProviderOperationError(
        ProviderError(provider="firecrawl", code="bot_blocked", status_code=403, message="blocked")
    )
    app = create_app(
        [
            _FailingAdapter("tavily", search_response=tav_ok),
            _FailingAdapter("brave", search_response=brave_ok),
            _FailingAdapter("firecrawl", search_error=fc_err),
        ],
        repository=repository,
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        pair = register_and_login(client, temp_email("polyweb-83a-e2e"))
        hdrs, owner = raw_auth_headers(pair["access_token"]), account_id_from_pair(pair)
        secrets: dict[str, str] = {}
        seeded = await seed_app_bound_project(
            repository, user_id=owner, app=app, monkeypatch=monkeypatch, secrets=secrets
        )
        pid = str(seeded.project_id)

        # 1) Single-provider response preserves vendor_request_id & matches Activity ?request_id=
        r_single = client.post(
            "/search",
            headers=hdrs,
            json={
                "project_id": pid,
                "query": "vendor id probe",
                "routing": {"mode": "require", "providers": ["tavily"]},
            },
        )
        assert r_single.status_code == 200
        tid = r_single.headers["x-trace-id"]
        assert r_single.headers["x-request-id"] == tid
        u_single = r_single.json()["usage"]
        assert u_single["request_id"] == tid
        assert u_single["metadata"]["vendor_request_id"] == "vendor-tav-999"
        assert isinstance(u_single["latency_ms"], int) and u_single["latency_ms"] >= 0
        traces = client.get(
            f"/api/v1/projects/{pid}/traces?request_id={u_single['request_id']}", headers=hdrs
        ).json()["items"]
        assert len(traces) == 1 and traces[0]["request_id"] == tid

        # 1b) Cache hit stamps its own request_id & latency_ms
        r_hit = client.post(
            "/search",
            headers=hdrs,
            json={
                "project_id": pid,
                "query": "vendor id probe",
                "routing": {"mode": "require", "providers": ["tavily"]},
            },
        )
        assert r_hit.status_code == 200 and r_hit.json()["cache"]["cached"] is True
        hit_tid = r_hit.headers["x-trace-id"]
        assert hit_tid != tid and r_hit.headers["x-request-id"] == hit_tid
        u_hit = r_hit.json()["usage"]
        assert u_hit["request_id"] == hit_tid
        assert isinstance(u_hit["latency_ms"], int) and u_hit["latency_ms"] >= 0

        # 2) Fan-out aggregated response stamps request_id & latency_ms
        r_fan = client.post(
            "/search",
            headers=hdrs,
            json={
                "project_id": pid,
                "query": "fanout probe",
                "routing": {"mode": "fanout", "providers": ["tavily", "brave"]},
            },
        )
        assert r_fan.status_code == 200
        fan_tid = r_fan.headers["x-trace-id"]
        assert r_fan.headers["x-request-id"] == fan_tid
        u_fan = r_fan.json()["usage"]
        assert u_fan["request_id"] == fan_tid
        assert isinstance(u_fan["latency_ms"], int) and u_fan["latency_ms"] >= 0

        # 3) Vault-pool budget 402 returns cap/remaining/window/reset + billed=False + request_id
        bgt_proj = await seed_execution_project(repository, user_id=owner)
        pid_bgt = str(bgt_proj.project_id)
        async with repository.session() as session:
            cred = await CredentialRepository(session).insert_credential(
                account_id=DEFAULT_INSTALLATION_ACCOUNT_ID,
                provider_type="tavily",
                owner_scope=CredentialOwnerScope.SYSTEM,
                owner_project_id=None,
                owner_user_id=owner,
                label="tavily-vault-83a",
                auth_mode="api_key",
                created_by=owner,
            )
            await app.state.secret_store.create_slot_in_session(
                session, credential_secret_slot(cred.id, 1), secrets["tavily"]
            )
            await KeyPoolRepository(session).create(
                credential_id=cred.id,
                project_id=bgt_proj.project_id,
                provider_type="tavily",
                created_by=owner,
                values=KeyPoolValues(
                    label="tavily-capped",
                    operations=frozenset({"search"}),
                    budget_limit=5000,
                    budget_window_seconds=2592000,
                ),
            )
            await materialize_pools(session, project_id=bgt_proj.project_id)
            await session.commit()
        r_bgt = client.post(
            "/search",
            headers=hdrs,
            json={
                "project_id": pid_bgt,
                "query": "pool budget 402",
                "routing": {"mode": "require", "providers": ["tavily"]},
            },
        )
        assert r_bgt.status_code == 402
        bgt_body = r_bgt.json()
        bgt_tid = r_bgt.headers["x-trace-id"]
        assert (
            bgt_body["code"],
            bgt_body["provider"],
            bgt_body["billed"],
            bgt_body["request_id"],
        ) == (
            "budget_exhausted",
            "tavily",
            False,
            bgt_tid,
        )
        assert (bgt_body["cap_usd"], bgt_body["remaining_usd"], bgt_body["window"]) == (
            "0.005",
            "0.005",
            "month",
        )
        assert bgt_body["reset_at"]
        bgt_traces = client.get(
            f"/api/v1/projects/{pid_bgt}/traces?request_id={bgt_body['request_id']}", headers=hdrs
        ).json()["items"]
        assert len(bgt_traces) == 1 and bgt_traces[0]["billed"] is False

        # 4) Forwarded MCP tool preserves structured 502 error & 402 budget context + request_id
        key_main = await key_for_account(repository, owner, seeded.project_id)
        key_bgt = await key_for_account(repository, owner, bgt_proj.project_id)
        monkeypatch.setenv("POLYWEB_EXECUTION_AUTHORITY_URL", "http://polyweb.test")
        get_settings.cache_clear()

        async def _fwd(req: httpx.Request) -> httpx.Response:
            resp = client.request(
                req.method,
                req.url.raw_path.decode(),
                headers=dict(req.headers),
                content=req.content,
            )
            return httpx.Response(
                resp.status_code, headers=dict(resp.headers), content=resp.content
            )

        http_cl = httpx.AsyncClient(
            transport=httpx.MockTransport(_fwd), base_url="http://polyweb.test"
        )
        fwd = ExecutionForwarder(
            base_url="http://polyweb.test", client=http_cl, timeout_seconds=5.0
        )
        monkeypatch.setattr(mcp_server, "ExecutionForwarder", lambda *a, **kw: fwd)
        server = mcp_server.create_server(
            [],
            repository=repository,
            auth_service=auth_service_for(repository),
            stdio_token=SecretStr(key_main.raw),
        )
        srv_bgt = mcp_server.create_server(
            [],
            repository=repository,
            auth_service=auth_service_for(repository),
            stdio_token=SecretStr(key_bgt.raw),
        )
        try:
            _, mcp_ok = await server.call_tool(
                "search",
                {
                    "request": {
                        "project_id": pid,
                        "query": "mcp ok probe",
                        "routing": {"mode": "require", "providers": ["tavily"]},
                    }
                },
            )
            with pytest.raises(ToolError) as exc_fc:
                await server.call_tool(
                    "search",
                    {
                        "request": {
                            "project_id": pid,
                            "query": "mcp fc blocked",
                            "routing": {"mode": "require", "providers": ["firecrawl"]},
                        }
                    },
                )
            with pytest.raises(ToolError) as exc_bgt:
                await srv_bgt.call_tool(
                    "search",
                    {
                        "request": {
                            "project_id": pid_bgt,
                            "query": "mcp pool budget",
                            "routing": {"mode": "require", "providers": ["tavily"]},
                        }
                    },
                )
        finally:
            await mcp_server.shutdown_injected_observability(server)
            await mcp_server.shutdown_injected_observability(srv_bgt)
            await http_cl.aclose()
            monkeypatch.delenv("POLYWEB_EXECUTION_AUTHORITY_URL", raising=False)
            get_settings.cache_clear()

        assert mcp_ok["usage"]["request_id"] and len(mcp_ok["usage"]["request_id"]) == 32
        assert isinstance(mcp_ok["usage"]["latency_ms"], int) and mcp_ok["usage"]["latency_ms"] >= 0
        ok_traces = client.get(
            f"/api/v1/projects/{pid}/traces?request_id={mcp_ok['usage']['request_id']}",
            headers=hdrs,
        ).json()["items"]
        assert len(ok_traces) == 1 and ok_traces[0]["outcome"] == "success"

        fc_msg = json.loads(str(exc_fc.value).split("Error executing tool search: ", 1)[-1])
        assert (fc_msg["code"], fc_msg["provider"], fc_msg["billed"], fc_msg["retryable"]) == (
            "provider_error",
            "firecrawl",
            False,
            False,
        )
        assert fc_msg["request_id"] and len(fc_msg["request_id"]) == 32
        assert "temporarily unavailable" not in fc_msg["detail"]

        mcp_bgt = json.loads(str(exc_bgt.value).split("Error executing tool search: ", 1)[-1])
        assert (mcp_bgt["code"], mcp_bgt["provider"], mcp_bgt["billed"]) == (
            "spend_exhausted",
            "tavily",
            False,
        )
        assert (mcp_bgt["cap_usd"], mcp_bgt["remaining_usd"], mcp_bgt["window"]) == (
            "0.005",
            "0.005",
            "month",
        )
        assert mcp_bgt["request_id"] and len(mcp_bgt["request_id"]) == 32
        matched = client.get(
            f"/api/v1/projects/{pid_bgt}/traces?request_id={mcp_bgt['request_id']}", headers=hdrs
        ).json()["items"]
        assert len(matched) == 1 and matched[0]["billed"] is False
