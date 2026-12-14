"""Integration tests for scoped, time-limited result replay (REST + MCP local & forwarded)."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from pydantic import SecretStr

from polyweb.adapters.base import ProviderAdapter
from polyweb.configuration.config import get_settings
from polyweb.mcp.server import create_server, shutdown_injected_observability
from polyweb.models.contracts import (
    CostEstimate,
    FetchedDocument,
    FetchRequest,
    FetchResponse,
    ProviderCapabilities,
    SearchRequest,
    SearchResponse,
    SearchResult,
    UsageEvent,
    UsageOperation,
)
from polyweb.models.project_permissions import ProjectPermission
from polyweb.persistence.storage import SQLiteRepository
from polyweb.routers.api import create_app
from polyweb.services.execution_forward import ExecutionForwarder
from tests.fixtures.api_keys import key_for_account
from tests.fixtures.auth import TEMP_PASSWORD, grant_system_admin, raw_auth_headers, temp_email
from tests.fixtures.execution import bind_existing_project, seed_execution_project


class _CountingAdapter(ProviderAdapter):
    def __init__(self, provider: str = "firecrawl") -> None:
        self._name = provider
        self.search_calls = 0
        self.fetch_calls = 0

    @property
    def name(self) -> str:
        return self._name

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(search=True, fetch=True, cost_estimate=True)

    async def search(self, request: SearchRequest) -> SearchResponse:
        self.search_calls += 1
        return SearchResponse(
            query=request.query,
            provider=self.name,
            results=[
                SearchResult(
                    title=f"Result for {request.query}",
                    url="https://example.com/item",
                    snippet="Detailed search snippet content for replay verification.",
                )
            ],
            usage=UsageEvent(
                provider=self.name,
                operation=UsageOperation.SEARCH,
                units=Decimal("1"),
                cost_usd=Decimal("0.005"),
                observed_at=datetime.now(UTC),
            ),
        )

    async def fetch(self, request: FetchRequest) -> FetchResponse:
        self.fetch_calls += 1
        return FetchResponse(
            provider=self.name,
            document=FetchedDocument(
                url=request.url,
                title="Fetched Page",
                content="Full fetched document body " * 30,
                fetched_at=datetime.now(UTC),
                metadata={"status_code": 200},
            ),
            usage=UsageEvent(
                provider=self.name,
                operation=UsageOperation.FETCH,
                units=Decimal("1"),
                cost_usd=Decimal("0.01"),
                observed_at=datetime.now(UTC),
            ),
        )

    async def estimate_cost(self, request: SearchRequest | FetchRequest) -> CostEstimate:
        op = UsageOperation.SEARCH if isinstance(request, SearchRequest) else UsageOperation.FETCH
        return CostEstimate(provider=self.name, operation=op, units=Decimal("1"))


def _usage_count(repo: SQLiteRepository) -> int:
    con = sqlite3.connect(repo.database_path)
    try:
        return int(con.execute("SELECT COUNT(*) FROM usage_events").fetchone()[0])
    finally:
        con.close()


@asynccontextmanager
async def _env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[Any, SQLiteRepository, httpx.AsyncClient, _CountingAdapter]]:
    monkeypatch.setenv("POLYWEB_ENCRYPTION_KEY", "replay-test-encryption-key")
    monkeypatch.setenv("POLYWEB_ENCRYPTION_KEY_FILE", str(tmp_path / "vault-key"))
    get_settings.cache_clear()
    repo = await SQLiteRepository.open(tmp_path / "replay.db")
    adapter = _CountingAdapter("firecrawl")
    try:
        app = create_app([adapter], repository=repo)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                yield app, repo, client, adapter
    finally:
        await repo.close()
        get_settings.cache_clear()


async def _user(
    client: httpx.AsyncClient, repo: SQLiteRepository, prefix: str, *, admin: bool = False
) -> tuple[UUID, dict[str, str]]:
    email = temp_email(prefix)
    reg = await client.post(
        "/auth/register",
        json={
            "email": email,
            "password": TEMP_PASSWORD,
            "username": f"{prefix}-u",
            "first_name": "T",
            "last_name": "U",
        },
    )
    assert reg.status_code == 201, reg.text
    uid = UUID(reg.json()["id"])
    if admin:
        await grant_system_admin(repo, uid)
    login = await client.post(
        "/auth/jwt/login", data={"username": email, "password": TEMP_PASSWORD}
    )
    assert login.status_code == 200, login.text
    return uid, raw_auth_headers(login.json()["access_token"])


async def _seed_project(
    repo: SQLiteRepository,
    app: Any,
    user_id: UUID,
    adapter: _CountingAdapter,
    monkeypatch: pytest.MonkeyPatch,
) -> UUID:
    proj = await seed_execution_project(repo, user_id=user_id)
    await bind_existing_project(
        repo, proj.project_id, user_id, [adapter], monkeypatch, app.state.secret_store
    )
    return proj.project_id


@pytest.mark.asyncio
async def test_rest_replay_no_extra_billing_zdr_exclusion_and_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, auth_secret: str
) -> None:
    async with _env(tmp_path, monkeypatch) as (app, repo, client, adapter):
        uid_a, hdr_a = await _user(client, repo, "rep-a", admin=True)
        uid_b, _ = await _user(client, repo, "rep-b", admin=True)
        tok_uid, hdr_tok = await _user(client, repo, "rep-tok")
        pid_a = await _seed_project(repo, app, uid_a, adapter, monkeypatch)
        pid_b = await _seed_project(repo, app, uid_b, adapter, monkeypatch)

        add_tok = await client.post(
            f"/api/v1/projects/{pid_a}/members",
            headers=hdr_a,
            json={"user_id": str(tok_uid), "permissions": int(ProjectPermission.TOKENS)},
        )
        assert add_tok.status_code == 201

        key_a = await key_for_account(repo, uid_a, pid_a)
        key_a_search = await key_for_account(repo, uid_a, pid_a, scopes={"search.execute"})
        key_b = await key_for_account(repo, uid_b, pid_b)
        key_rev = await key_for_account(repo, uid_a, pid_a)
        rev = await client.delete(
            f"/api/v1/projects/{pid_a}/api-keys/{key_rev.api_key_id}", headers=hdr_a
        )
        assert rev.status_code == 204

        # 1. Paid search + fetch -> replay full & summary with 0 extra adapter/usage writes.
        s_resp = await client.post(
            "/search", json={"query": "replay test"}, headers=key_a.headers()
        )
        assert s_resp.status_code == 200, s_resp.text
        s_body = s_resp.json()
        s_id = s_body["usage"]["request_id"]
        assert s_id and s_id == s_resp.headers["x-request-id"]

        f_resp = await client.post(
            "/fetch", json={"url": "https://example.com/page"}, headers=key_a.headers()
        )
        assert f_resp.status_code == 200, f_resp.text
        f_body = f_resp.json()
        f_id = f_body["usage"]["request_id"]
        assert f_id and f_id == f_resp.headers["x-request-id"]

        usage_before = _usage_count(repo)
        assert (adapter.search_calls, adapter.fetch_calls) == (1, 1)

        r_sum = await client.get(f"/results/{s_id}?view=summary", headers=key_a.headers())
        assert r_sum.status_code == 200 and r_sum.headers["cache-control"] == "no-store"
        assert r_sum.json()["result"] is None and r_sum.json()["summary"]["kind"] == "search"
        assert r_sum.json()["summary"]["result_count"] == 1

        # Default view is full, and re-reading repeatedly stays idempotent with zero spend.
        for _ in range(2):
            r_full = await client.get(f"/results/{s_id}", headers=key_a.headers())
            assert r_full.status_code == 200 and r_full.headers["cache-control"] == "no-store"
            assert r_full.json()["result"] == s_body

        f_full = await client.get(f"/results/{f_id}?view=full", headers=key_a.headers())
        assert f_full.status_code == 200 and f_full.json()["result"] == f_body
        assert f_full.json()["summary"]["kind"] == "fetch"
        assert f_full.json()["summary"]["status_code"] == 200
        assert (adapter.search_calls, adapter.fetch_calls) == (1, 1)
        assert _usage_count(repo) == usage_before

        # Cache-hit second search gets its own replayable request_id with cached=True & cost=0.
        s_hit = await client.post("/search", json={"query": "replay test"}, headers=key_a.headers())
        assert s_hit.status_code == 200 and s_hit.json().get("cache", {}).get("cached") is True
        s_hit_id = s_hit.json()["usage"]["request_id"]
        assert s_hit_id and s_hit_id != s_id
        hit_replay = await client.get(f"/results/{s_hit_id}?view=summary", headers=key_a.headers())
        assert hit_replay.status_code == 200
        assert hit_replay.json()["summary"]["cached"] is True
        assert Decimal(hit_replay.json()["summary"]["cost_usd"]) == Decimal("0")
        assert adapter.search_calls == 1

        # 2. Tenant isolation + scope isolation + missing ID return identical non-revealing 404.
        missing = await client.get(f"/results/{'f' * 32}", headers=key_a.headers())
        cross = await client.get(f"/results/{s_id}", headers=key_b.headers())
        wrong_scope = await client.get(f"/results/{f_id}", headers=key_a_search.headers())
        for resp in (missing, cross, wrong_scope):
            assert resp.status_code == 404
            assert resp.json() == {"detail": "result not found"}
            assert resp.headers["cache-control"] == "no-store"

        # 3. Auth, RBAC, method, and validation boundaries.
        assert (await client.get(f"/results/{s_id}")).status_code == 401
        assert (await client.get(f"/results/{s_id}", headers=key_rev.headers())).status_code == 401
        assert (await client.post(f"/results/{s_id}", headers=key_a.headers())).status_code == 401
        assert (await client.delete(f"/results/{s_id}", headers=key_a.headers())).status_code == 401
        assert (await client.get("/results/bad!id", headers=key_a.headers())).status_code == 400
        assert (
            await client.get(f"/results/{s_id}?view=invalid", headers=key_a.headers())
        ).status_code == 422
        assert (await client.get(f"/results/{s_id}", headers=hdr_a)).status_code == 422
        assert (
            await client.get(f"/results/{s_id}?project_id={pid_a}", headers=hdr_a)
        ).status_code == 200
        assert (
            await client.get(f"/results/{s_id}?project_id={pid_a}", headers=hdr_tok)
        ).status_code == 403

        # 4. ZDR requests (request-level + provider-level + project metadata-only) are NEVER stored.
        zdr_fetch = await client.post(
            "/fetch",
            json={"url": "https://example.com/private", "zero_data_retention": True},
            headers=key_a.headers(),
        )
        assert zdr_fetch.status_code == 200
        zdr_fetch_id = zdr_fetch.json()["usage"]["request_id"]
        assert (
            await client.get(f"/results/{zdr_fetch_id}", headers=key_a.headers())
        ).status_code == 404

        zdr_search = await client.post(
            "/search",
            json={"query": "sensitive", "providerOptions": {"firecrawl": {"enterprise": ["zdr"]}}},
            headers=key_a.headers(),
        )
        assert zdr_search.status_code == 200
        zdr_search_id = zdr_search.json()["usage"]["request_id"]
        assert (
            await client.get(f"/results/{zdr_search_id}", headers=key_a.headers())
        ).status_code == 404

        # Project-level metadata-only policy suppresses replay.
        cur_settings = await client.get(f"/api/v1/projects/{pid_a}/settings", headers=hdr_a)
        assert cur_settings.status_code == 200, cur_settings.text
        rev_num = cur_settings.json()["project_revision"]
        put_meta = await client.put(
            f"/api/v1/projects/{pid_a}/settings",
            headers=hdr_a,
            json={"expected_revision": rev_num, "trace": {"detail": "metadata"}},
        )
        assert put_meta.status_code == 200, put_meta.text
        meta_search = await client.post(
            "/search", json={"query": "project zdr", "cache_mode": "live"}, headers=key_a.headers()
        )
        assert meta_search.status_code == 200
        meta_id = meta_search.json()["usage"]["request_id"]
        meta_get = await client.get(f"/results/{meta_id}", headers=key_a.headers())
        assert meta_get.status_code == 404 and meta_get.json() == {"detail": "result not found"}


def _tool_json(call: Any, *, err: bool = False) -> dict[str, Any]:
    assert bool(call.isError) is err, call.content
    text = str(call.content[0].text)
    return json.loads(text[text.index("{") :] if err else text)


@pytest.mark.asyncio
async def test_mcp_get_result_local_and_forwarded_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, auth_secret: str
) -> None:
    async with _env(tmp_path, monkeypatch) as (api_app, repo, client, adapter):
        uid_a, _ = await _user(client, repo, "mcp-a", admin=True)
        uid_b, _ = await _user(client, repo, "mcp-b", admin=True)
        pid_a = await _seed_project(repo, api_app, uid_a, adapter, monkeypatch)
        pid_b = await _seed_project(repo, api_app, uid_b, adapter, monkeypatch)
        key_a = await key_for_account(repo, uid_a, pid_a)
        key_b = await key_for_account(repo, uid_b, pid_b)

        # --- Local MCP mode ---
        local_server = create_server([adapter], repository=repo, stdio_token=SecretStr(key_a.raw))
        try:
            async with create_connected_server_and_client_session(local_server) as session:
                s_payload = _tool_json(
                    await session.call_tool("search", {"request": {"query": "local mcp"}})
                )
                s_rid = s_payload["usage"]["request_id"]
                assert s_rid

                calls_before, usage_before = adapter.search_calls, _usage_count(repo)
                def_body = _tool_json(await session.call_tool("get_result", {"request_id": s_rid}))
                assert def_body["request_id"] == s_rid and def_body["result"] is None
                assert def_body["summary"]["kind"] == "search"

                full_body = _tool_json(
                    await session.call_tool("get_result", {"request_id": s_rid, "view": "full"})
                )
                assert full_body["result"] == s_payload
                assert adapter.search_calls == calls_before and _usage_count(repo) == usage_before

                miss_err = _tool_json(
                    await session.call_tool("get_result", {"request_id": "0" * 32}), err=True
                )
                assert (miss_err["code"], miss_err["retryable"], miss_err["billed"]) == (
                    "not_found",
                    False,
                    False,
                )
        finally:
            await shutdown_injected_observability(local_server)

        # --- Forwarded MCP -> REST API mode ---
        monkeypatch.setenv("POLYWEB_EXECUTION_AUTHORITY_URL", "http://test")
        get_settings.cache_clear()
        monkeypatch.setattr(
            "polyweb.mcp.server._execution_forwarder",
            lambda url, _s: ExecutionForwarder(url or "http://test", client=client),
        )
        fwd_a = create_server([adapter], repository=repo, stdio_token=SecretStr(key_a.raw))
        fwd_b = create_server([adapter], repository=repo, stdio_token=SecretStr(key_b.raw))
        try:
            async with create_connected_server_and_client_session(fwd_a) as session_a:
                f_payload = _tool_json(
                    await session_a.call_tool(
                        "fetch", {"request": {"url": "https://example.com/fwd"}}
                    )
                )
                f_rid = f_payload["usage"]["request_id"]
                assert f_rid

                fetch_before, usage_before = adapter.fetch_calls, _usage_count(repo)
                sum_body = _tool_json(
                    await session_a.call_tool("get_result", {"request_id": f_rid})
                )
                assert sum_body["result"] is None and sum_body["summary"]["kind"] == "fetch"

                full_fwd = _tool_json(
                    await session_a.call_tool("get_result", {"request_id": f_rid, "view": "full"})
                )
                assert full_fwd["result"] == f_payload
                assert adapter.fetch_calls == fetch_before and _usage_count(repo) == usage_before

            # Cross-project forwarded MCP call gets non-revealing structured not_found.
            async with create_connected_server_and_client_session(fwd_b) as session_b:
                cross_err = _tool_json(
                    await session_b.call_tool("get_result", {"request_id": f_rid}), err=True
                )
                assert (cross_err["code"], cross_err["retryable"], cross_err["billed"]) == (
                    "not_found",
                    False,
                    False,
                )
        finally:
            await shutdown_injected_observability(fwd_a)
            await shutdown_injected_observability(fwd_b)
            get_settings.cache_clear()
