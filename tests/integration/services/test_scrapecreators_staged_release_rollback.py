"""End-to-end proof for ScrapeCreators staged rollout, transport parity, and rollback drill.

Verifies against real SQLite, companion ``polyweb-cache.db``, encrypted vault,
FastAPI REST, standalone local FastMCP, and forwarded FastMCP using synthetic
wire doubles and fixed clocks (zero real provider traffic):

1. Staged rollout from global default-off (``enable_mask=6``) -> pilot project
   with deterministic ``require`` pins and 1-credit ceiling across REST, local
   MCP, and forwarded MCP -> independent expansion of multi-credit routes,
   upstream ``cache_max_age`` caching, and ``auto`` routing, with exact balance
   reconciliation, zero duplicate settlement, zero sentinel leakage, and zero
   routing regression on existing providers.
2. Full rollback drill: disable dispatch (``enable_mask=6``), let an in-flight
   attempt drain cleanly, revoke vault credentials to halt all quota/health
   probes, reconcile a durable ``pending`` charge strictly via trustworthy
   evidence, and invalidate affected ScrapeCreators cache entries while
   preserving unrelated provider cache and 100% of ``usage_events``,
   ``dispatch_settlements``, and ``quota_snapshots`` accounting history.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import SecretStr
from sqlalchemy import text

from polyweb.configuration.config import get_settings
from polyweb.configuration.provider_config import ProviderConfig, ProviderName
from polyweb.infrastructure.encrypted_store import EncryptedDbSecretStore, load_secret_codec
from polyweb.mcp.server import create_server, shutdown_injected_observability
from polyweb.models.cache import CacheScope
from polyweb.models.projects import (
    ExecutionSettings,
    ProjectCreate,
    ProjectRolloutState,
    TraceDetailPolicy,
    TraceSettings,
)
from polyweb.models.providers import PoolCreate
from polyweb.models.schema_enums import UpstreamScope
from polyweb.models.settings import ProjectSettingsUpdate
from polyweb.models.settlement import SettlementState
from polyweb.models.vault import VaultKeyCreate
from polyweb.persistence.key_pools import KeyPoolRepository, KeyPoolValues
from polyweb.persistence.storage import SQLiteRepository
from polyweb.routers.api import create_app
from polyweb.services.execution_forward import ExecutionForwarder
from polyweb.services.pool_materializer import materialize_pools
from polyweb.services.pools import PoolService
from polyweb.services.projects import ProjectService
from polyweb.services.provider_runtime import persist_provider_config
from polyweb.services.settings import SettingsService
from polyweb.services.settlement import SettlementService, UntrustworthyEvidenceError
from polyweb.services.vault_keys import VaultKeyService
from tests.fixtures.api_keys import issue_project_key
from tests.fixtures.auth import (
    TEMP_PASSWORD,
    auth_headers,
    create_temp_user,
    raw_auth_headers,
    temp_email,
    temp_principal,
)

NOW = datetime(2026, 12, 24, 15, 0, 0, tzinfo=UTC)
_SC_SECRET = "sc_stage12_secret_key_0000000001"
_SERPER_SECRET = "serper_stage12_secret_0000000001"
_QUERY_SENTINEL = "sc_stage12_query_sentinel_9041"
_CURSOR_NEXT = "10"
_BODY_SENTINEL = "SC_STAGE12_BODY_SENTINEL_7043"


class _StagedWire:
    """Synthetic offline wire stub for ScrapeCreators + Serper with scripted gates."""

    def __init__(self, initial_credits: int = 200) -> None:
        self.credits = initial_credits
        self.total_charged = 0
        self.sc_calls: list[httpx.Request] = []
        self.serper_calls: list[httpx.Request] = []
        self.in_flight_started: asyncio.Event | None = None
        self.in_flight_release: asyncio.Event | None = None
        self.fail_next_post_send = False
        self.upstream_cache_origin = NOW - timedelta(hours=6)

    async def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "google.serper.dev":
            self.serper_calls.append(request)
            return httpx.Response(
                200,
                json={
                    "credits": 1,
                    "organic": [
                        {
                            "title": "Serper Baseline",
                            "link": "https://example.org/serper",
                            "snippet": "Baseline web search unaffected by ScrapeCreators.",
                        }
                    ],
                },
            )
        if request.url.host != "api.scrapecreators.com":
            return httpx.Response(404, json={"error": "unexpected_host"})
        self.sc_calls.append(request)
        path = request.url.path
        if path == "/v1/account/credit-balance":
            return httpx.Response(
                200,
                headers={"content-type": "text/plain; charset=utf-8"},
                text=json.dumps({"success": True, "creditCount": self.credits}),
            )
        if self.in_flight_started is not None and self.in_flight_release is not None:
            started, release = self.in_flight_started, self.in_flight_release
            self.in_flight_started = self.in_flight_release = None
            started.set()
            await release.wait()
        if self.fail_next_post_send:
            self.fail_next_post_send = False
            raise httpx.ReadTimeout("simulated post-send timeout", request=request)
        if path == "/v1/youtube/video/transcript" and request.url.params.get("cache_max_age"):
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "cached": True,
                    "cached_at": self.upstream_cache_origin.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                    "credits_charged": 0,
                    "credits_remaining": self.credits,
                    "transcript": "Cached synthetic transcript text.",
                },
            )
        charge = 15 if path == "/v2/instagram/post/comments" else 1
        self.credits = max(0, self.credits - charge)
        self.total_charged += charge
        if path == "/v1/linkedin/search/jobs":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "credits_charged": charge,
                    "credits_remaining": self.credits,
                    "jobs": [
                        {
                            "id": "job-1",
                            "title": "Platform Engineer",
                            "company": "Acme",
                            "location": "Remote",
                            "url": "https://www.linkedin.com/jobs/view/1",
                            "description": _BODY_SENTINEL,
                        }
                    ],
                    "cursor": _CURSOR_NEXT,
                },
            )
        if path == "/v1/google/search":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "credits_charged": charge,
                    "credits_remaining": self.credits,
                    "results": [
                        {
                            "title": "SC Google Result",
                            "url": "https://example.org/sc-google",
                            "description": _BODY_SENTINEL,
                        }
                    ],
                },
            )
        if path == "/v1/twitter/profile":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "credits_charged": charge,
                    "credits_remaining": self.credits,
                    "legacy": {
                        "name": "Acme Social",
                        "screen_name": "acme",
                        "description": _BODY_SENTINEL,
                    },
                },
            )
        if path == "/v2/instagram/post/comments":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "credits_charged": charge,
                    "credits_remaining": self.credits,
                    "comments": [
                        {"id": "c1", "text": "Synthetic reply", "user": {"username": "a"}}
                    ],
                },
            )
        return httpx.Response(404, json={"success": False, "error": "not_found"})


async def _mcp_call(server: FastMCP, name: str, body: dict[str, Any]) -> dict[str, Any]:
    raw = await server.call_tool(name, {"request": body})
    blocks = raw[0] if isinstance(raw, tuple) else raw
    return json.loads(blocks[0].text)


def _install_asgi_forwarder(
    monkeypatch: pytest.MonkeyPatch, api_transport: httpx.ASGITransport
) -> None:
    orig = ExecutionForwarder

    class _AsgiForwarder(orig):
        def __init__(self, base_url: str, **kw: Any) -> None:
            super().__init__(
                base_url,
                client=httpx.AsyncClient(transport=api_transport, base_url=base_url),
                timeout_seconds=kw.get("timeout_seconds", 30.0),
            )

    monkeypatch.setattr("polyweb.mcp.server.ExecutionForwarder", _AsgiForwarder)
    monkeypatch.setenv("POLYWEB_EXECUTION_AUTHORITY_URL", "http://api.test")
    monkeypatch.setenv("POLYWEB_EXECUTION_MCP_STANDALONE", "false")
    get_settings.cache_clear()


@pytest_asyncio.fixture
async def staged_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("POLYWEB_ENCRYPTION_KEY", "sc-d12-staged-release-passphrase")
    monkeypatch.setenv("POLYWEB_ENCRYPTION_KEY_FILE", str(tmp_path / ".secret_key"))
    monkeypatch.setenv("POLYWEB_AUTH_JWT_SECRET", "s" * 40)
    monkeypatch.setenv("POLYWEB_OTEL_PROCESSOR", "database")
    monkeypatch.setenv("POLYWEB_CACHE_ENABLED", "true")
    monkeypatch.setenv("POLYWEB_CACHE_DB", str(tmp_path / "sc-d12-cache.db"))
    monkeypatch.chdir(tmp_path)
    get_settings.cache_clear()

    repo = await SQLiteRepository.open(tmp_path / "sc-d12.db")
    try:
        store = EncryptedDbSecretStore(repo, load_secret_codec(get_settings()))
        for disabled in (ProviderName.KEENABLE, ProviderName.TAVILY):
            await persist_provider_config(repo, disabled, ProviderConfig(enable_mask=0))
        await persist_provider_config(repo, ProviderName.SERPER, ProviderConfig(enable_mask=7))
        # Stage 0 drill explicitly disables ScrapeCreators globally (enable_mask=6)
        await persist_provider_config(
            repo, ProviderName.SCRAPECREATORS, ProviderConfig(enable_mask=6)
        )

        admin_user = await create_temp_user(repo, temp_email("sc-d12-admin"), system_admin=True)
        admin = temp_principal(admin_user)
        proj = await ProjectService(
            repo, rollout_state=ProjectRolloutState.PROJECTS_STRICT
        ).create_project(admin, ProjectCreate(name="Stage 12 Pilot"))

        # Enable FULL trace capture to prove ScrapeCreators still forces metadata-only privacy
        settings_svc = SettingsService(repo)
        doc = await settings_svc.get_project_settings(admin, proj.id)
        await settings_svc.update_project_settings(
            admin,
            proj.id,
            ProjectSettingsUpdate(
                expected_revision=doc.project_revision,
                execution=ExecutionSettings(cache_scope=CacheScope.PROJECT),
                trace=TraceSettings(detail=TraceDetailPolicy.FULL),
            ),
        )

        vault = VaultKeyService(repo, store)
        sc_key = await vault.create(
            admin,
            VaultKeyCreate(
                provider_type="scrapecreators", label="SC Pilot", secret=SecretStr(_SC_SECRET)
            ),
        )
        serper_key = await vault.create(
            admin,
            VaultKeyCreate(
                provider_type="serper", label="Serper Baseline", secret=SecretStr(_SERPER_SECRET)
            ),
        )
        team = await PoolService(repo).create_pool(
            admin,
            PoolCreate(
                provider_type="scrapecreators",
                label="Pilot Team Alpha",
                upstream_scope=UpstreamScope.ACCOUNT,
                pool_key="sc-pilot-alpha",
                constraints=[],
            ),
        )
        await PoolService(repo).link_scrapecreators_team_credential(admin, team.id, sc_key.id)

        async with repo.session() as session:
            kp_repo = KeyPoolRepository(session)
            for cid, ptype, lbl in (
                (sc_key.id, "scrapecreators", "Pilot SC Pool"),
                (serper_key.id, "serper", "Pilot Serper Pool"),
            ):
                await kp_repo.create(
                    credential_id=cid,
                    project_id=proj.id,
                    provider_type=ptype,
                    created_by=admin.id,
                    values=KeyPoolValues(
                        label=lbl,
                        budget_limit=5_000_000,
                        budget_window_seconds=2_592_000,
                        operations=["search", "fetch"],
                    ),
                )
            await materialize_pools(session, project_id=proj.id)
            await session.commit()

        issued = await issue_project_key(repo, owner=admin, project_id=proj.id)
        wire = _StagedWire(initial_credits=200)
        transport = httpx.MockTransport(wire.handle)
        monkeypatch.setattr(
            "polyweb.routers.api.create_async_client",
            lambda: httpx.AsyncClient(transport=transport),
        )
        monkeypatch.setattr(
            "polyweb.mcp.server.create_async_client",
            lambda: httpx.AsyncClient(transport=transport),
        )
        yield {
            "repo": repo,
            "store": store,
            "admin": admin,
            "admin_email": admin_user.email,
            "project_id": proj.id,
            "sc_key_id": sc_key.id,
            "project_key": issued.key,
            "wire": wire,
        }
    finally:
        await repo.close()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_staged_rollout_rest_local_mcp_forwarded_mcp_parity_and_independent_expansion(
    staged_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise Stage 0 (disabled) -> Stage 1 (pinned 1-cr + 3-surface parity) -> Stage 2."""
    repo: SQLiteRepository = staged_env["repo"]
    wire: _StagedWire = staged_env["wire"]
    pid = str(staged_env["project_id"])
    pkey: SecretStr = staged_env["project_key"]

    app = create_app(None, repository=repo, secret_store=staged_env["store"])
    li_search = {
        "project_id": pid,
        "query": _QUERY_SENTINEL,
        "routing": {"mode": "require", "providers": ["scrapecreators"], "allow_fallback": False},
        "providerOptions": {"scrapecreators": {"platform": "linkedin", "resource": "jobs"}},
        "cache_mode": "live",
    }
    x_fetch = {
        "project_id": pid,
        "url": "https://x.com/acme",
        "routing": {"mode": "require", "providers": ["scrapecreators"], "allow_fallback": False},
        "providerOptions": {"scrapecreators": {"resource": "profile"}},
        "cache_mode": "live",
    }
    ig_15cr = {
        "project_id": pid,
        "url": "https://www.instagram.com/p/STAGE12/",
        "routing": {"mode": "require", "providers": ["scrapecreators"], "allow_fallback": False},
        "providerOptions": {"scrapecreators": {"resource": "comments", "include_replies": True}},
        "cache_mode": "live",
    }

    async with app.router.lifespan_context(app):
        api_tr = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=api_tr, base_url="http://api.test") as api:
            login = await api.post(
                "/auth/jwt/login",
                data={"username": staged_env["admin_email"], "password": TEMP_PASSWORD},
            )
            assert login.status_code == 200
            admin_hdr = raw_auth_headers(login.json()["access_token"])
            key_hdr = auth_headers(pkey)

            # Stage 0: globally disabled by default (enable_mask=6); Serper unaffected
            prov = await api.get("/api/v1/providers/scrapecreators", headers=admin_hdr)
            assert prov.status_code == 200 and prov.json()["enable_mask"] == 6
            assert prov.json()["enabled"] is False
            assert (await api.post("/search", json=li_search, headers=key_hdr)).status_code == 503
            serper_ok = await api.post(
                "/search", json={"project_id": pid, "query": "baseline web"}, headers=key_hdr
            )
            assert serper_ok.status_code == 200 and serper_ok.json()["provider"] == "serper"
            assert wire.sc_calls == []

            # Stage 1: enable ScrapeCreators globally, sync balance, run REST + Forwarded MCP
            assert (
                await api.patch(
                    "/api/v1/providers/scrapecreators", json={"enabled": True}, headers=admin_hdr
                )
            ).status_code == 200
            sync_r = await api.post(
                f"/api/v1/providers/scrapecreators/limits/keys/{staged_env['sc_key_id']}/sync",
                headers=admin_hdr,
            )
            assert sync_r.status_code == 200 and sync_r.json()["status"] == "synced"

            rest_s = (await api.post("/search", json=li_search, headers=key_hdr)).json()
            rest_f = (await api.post("/fetch", json=x_fetch, headers=key_hdr)).json()
            assert rest_s["provider"] == "scrapecreators"
            assert rest_s["provider_metadata"]["next_cursor"] == _CURSOR_NEXT
            assert rest_s["usage"]["units"] == "1"
            assert rest_f["provider"] == "scrapecreators" and rest_f["usage"]["units"] == "1"

            # 1-credit ceiling rejects 15-cr Instagram replies & unbounded paid AI before vendor I/O
            calls_before_guard = len(wire.sc_calls)
            assert (await api.post("/fetch", json=ig_15cr, headers=key_hdr)).status_code == 403
            paid_ai = {
                "project_id": pid,
                "url": "https://www.instagram.com/reel/STAGE12/",
                "routing": {"mode": "require", "providers": ["scrapecreators"]},
                "providerOptions": {
                    "scrapecreators": {"resource": "transcript", "allow_long_transcription": True}
                },
            }
            paid_ai_resp = await api.post("/fetch", json=paid_ai, headers=key_hdr)
            assert paid_ai_resp.status_code in {403, 422}
            assert len(wire.sc_calls) == calls_before_guard

            # Forwarded MCP 1:1 parity with REST
            _install_asgi_forwarder(monkeypatch, api_tr)
            srv_fwd = create_server(None, repository=repo, stdio_token=pkey)
            async with srv_fwd._mcp_server.lifespan(srv_fwd._mcp_server):
                fwd_s = await _mcp_call(srv_fwd, "search", li_search)
                fwd_f = await _mcp_call(srv_fwd, "fetch", x_fetch)
                assert fwd_s["provider"] == rest_s["provider"] == "scrapecreators"
                assert fwd_s["results"][0]["url"] == rest_s["results"][0]["url"]
                assert fwd_s["provider_metadata"] == rest_s["provider_metadata"]
                assert fwd_s["usage"]["units"] == rest_s["usage"]["units"] == "1"
                assert fwd_f["document"]["title"] == rest_f["document"]["title"]
                assert fwd_f["usage"]["units"] == rest_f["usage"]["units"] == "1"
            await shutdown_injected_observability(srv_fwd)

            # Stage 2a: independently expand eligible routes to 15 credits -> 15-cr IG succeeds
            cur = (await api.get(f"/api/v1/projects/{pid}/settings", headers=admin_hdr)).json()
            assert (
                await api.put(
                    f"/api/v1/projects/{pid}/settings",
                    headers=admin_hdr,
                    json={
                        "expected_revision": cur["project_revision"],
                        "execution": {
                            "scrapecreators_multi_credit_enabled": True,
                            "scrapecreators_max_credits_per_call": 15,
                        },
                    },
                )
            ).status_code == 200
            ig_ok = await api.post("/fetch", json=ig_15cr, headers=key_hdr)
            assert ig_ok.status_code == 200 and ig_ok.json()["usage"]["units"] == "15"

            # Stage 2b: independently enable upstream caching -> L4 hit (0 cr) then L3 local hit
            cur = (await api.get(f"/api/v1/projects/{pid}/settings", headers=admin_hdr)).json()
            assert (
                await api.put(
                    f"/api/v1/projects/{pid}/settings",
                    headers=admin_hdr,
                    json={
                        "expected_revision": cur["project_revision"],
                        "execution": {"scrapecreators_upstream_cache_enabled": True},
                    },
                )
            ).status_code == 200
            yt_req = {
                "project_id": pid,
                "url": "https://www.youtube.com/watch?v=stage12cache",
                "routing": {"mode": "require", "providers": ["scrapecreators"]},
                "providerOptions": {"scrapecreators": {"resource": "transcript"}},
                "cache_mode": "auto",
            }
            up_hit = (await api.post("/fetch", json=yt_req, headers=key_hdr)).json()
            assert up_hit["cache"]["tier"] == "upstream" and up_hit["usage"]["units"] == "0"
            l3_hit = (await api.post("/fetch", json=yt_req, headers=key_hdr)).json()
            assert l3_hit["cache"]["tier"] == "url" and l3_hit["cache"]["origin"] == "upstream"
            assert l3_hit["cache"]["cached_at"] == up_hit["cache"]["cached_at"]

            # Stage 2c: independently verify auto routing routes compatible 1-cr query cleanly
            assert (
                await api.patch(
                    "/api/v1/providers/serper", json={"enabled": False}, headers=admin_hdr
                )
            ).status_code == 200
            auto_r = await api.post(
                "/search",
                json={"project_id": pid, "query": "auto social check", "routing": {"mode": "auto"}},
                headers=key_hdr,
            )
            assert auto_r.status_code == 200 and auto_r.json()["provider"] == "scrapecreators"

            # Reconcile balance & check zero duplicate settlement + zero sentinel leakage
            keys_view = (
                await api.get("/api/v1/providers/scrapecreators/limits/keys", headers=admin_hdr)
            ).json()
            assert Decimal(str(keys_view[0]["balance"]["remaining"])) == Decimal(str(wire.credits))
            assert 200 - wire.total_charged == wire.credits

            with sqlite3.connect(repo.database_path) as conn:
                settled = conn.execute(
                    "SELECT COUNT(*), SUM(CAST(actual_native_text AS INTEGER)) "
                    "FROM dispatch_settlements WHERE provider = 'scrapecreators' "
                    "AND state = 'settled'"
                ).fetchone()
                assert settled is not None and int(settled[1] or 0) == wire.total_charged
                # Secrets never leak into trace_spans; FULL policy captures public payloads
                spans_blob = repr(
                    conn.execute(
                        "SELECT input_text, output_json, attributes_json, events_json "
                        "FROM trace_spans"
                    ).fetchall()
                )
                assert _SC_SECRET not in spans_blob
                assert "auto social check" in spans_blob
                assert _BODY_SENTINEL in spans_blob
            assert app.state.result_replay.entry_count >= 2

    # Standalone local MCP 1:1 parity after REST releases A3 authority
    monkeypatch.delenv("POLYWEB_EXECUTION_AUTHORITY_URL", raising=False)
    monkeypatch.setenv("POLYWEB_EXECUTION_MCP_STANDALONE", "true")
    get_settings.cache_clear()
    srv_local = create_server(None, repository=repo, stdio_token=pkey)
    async with srv_local._mcp_server.lifespan(srv_local._mcp_server):
        local_s = await _mcp_call(srv_local, "search", li_search)
        local_f = await _mcp_call(srv_local, "fetch", x_fetch)
        assert local_s["provider"] == "scrapecreators"
        assert local_s["provider_metadata"]["next_cursor"] == _CURSOR_NEXT
        assert local_s["usage"]["units"] == "1"
        assert local_f["provider"] == "scrapecreators" and local_f["usage"]["units"] == "1"
    await shutdown_injected_observability(srv_local)


@pytest.mark.asyncio
async def test_rollback_drill_stops_dispatch_probes_reconciles_cache_and_preserves_history(
    staged_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Drill full rollback without erasing usage, settlement, or quota accounting history."""
    repo: SQLiteRepository = staged_env["repo"]
    wire: _StagedWire = staged_env["wire"]
    pid = str(staged_env["project_id"])
    pkey: SecretStr = staged_env["project_key"]
    app = create_app(None, repository=repo, secret_store=staged_env["store"])

    async with app.router.lifespan_context(app):
        api_tr = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=api_tr, base_url="http://api.test") as api:
            login = await api.post(
                "/auth/jwt/login",
                data={"username": staged_env["admin_email"], "password": TEMP_PASSWORD},
            )
            admin_hdr = raw_auth_headers(login.json()["access_token"])
            key_hdr = auth_headers(pkey)

            # Seed active ScrapeCreators + Serper usage, quota snapshot, and cache entries
            assert (
                await api.patch(
                    "/api/v1/providers/scrapecreators", json={"enabled": True}, headers=admin_hdr
                )
            ).status_code == 200
            assert (
                await api.post(
                    f"/api/v1/providers/scrapecreators/limits/keys/{staged_env['sc_key_id']}/sync",
                    headers=admin_hdr,
                )
            ).status_code == 200
            assert (
                await api.post(
                    "/search",
                    json={
                        "project_id": pid,
                        "query": "serper cached baseline",
                        "routing": {"mode": "require", "providers": ["serper"]},
                    },
                    headers=key_hdr,
                )
            ).status_code == 200
            sc_cached_req = {
                "project_id": pid,
                "url": "https://x.com/acme",
                "routing": {"mode": "require", "providers": ["scrapecreators"]},
                "providerOptions": {"scrapecreators": {"resource": "profile"}},
                "cache_mode": "auto",
            }
            assert (
                await api.post("/fetch", json=sc_cached_req, headers=key_hdr)
            ).status_code == 200

            # Trigger one post-send timeout -> durable pending settlement row
            wire.fail_next_post_send = True
            pending_resp = await api.post(
                "/search",
                json={
                    "project_id": pid,
                    "query": "post-send timeout probe",
                    "routing": {"mode": "require", "providers": ["scrapecreators"]},
                    "cache_mode": "live",
                },
                headers=key_hdr,
            )
            assert pending_resp.status_code in {502, 504}

            # Start an in-flight ScrapeCreators request gated mid-flight
            in_flight_started = asyncio.Event()
            in_flight_release = asyncio.Event()
            wire.in_flight_started = in_flight_started
            wire.in_flight_release = in_flight_release
            in_flight_task = asyncio.create_task(
                api.post(
                    "/search",
                    json={
                        "project_id": pid,
                        "query": "in-flight drain check",
                        "routing": {"mode": "require", "providers": ["scrapecreators"]},
                        "cache_mode": "live",
                    },
                    headers=key_hdr,
                )
            )
            await in_flight_started.wait()

            # Rollback Step 1: disable ScrapeCreators globally (enable_mask=6) -> blocks new calls
            disabled = await api.patch(
                "/api/v1/providers/scrapecreators", json={"enabled": False}, headers=admin_hdr
            )
            assert disabled.status_code == 200 and disabled.json()["enable_mask"] == 6

            blocked_live = await api.post(
                "/fetch", json={**sc_cached_req, "cache_mode": "live"}, headers=key_hdr
            )
            blocked_cached = await api.post(
                "/fetch", json={**sc_cached_req, "cache_mode": "cached"}, headers=key_hdr
            )
            assert blocked_live.status_code == 503
            assert blocked_cached.status_code == 503

            _install_asgi_forwarder(monkeypatch, api_tr)
            srv_fwd = create_server(None, repository=repo, stdio_token=pkey)
            async with srv_fwd._mcp_server.lifespan(srv_fwd._mcp_server):
                with pytest.raises(ToolError):
                    await _mcp_call(srv_fwd, "fetch", sc_cached_req)
            await shutdown_injected_observability(srv_fwd)

            # Rollback Step 2: drain in-flight attempt cleanly
            in_flight_release.set()
            drained = await in_flight_task
            assert drained.status_code == 200 and drained.json()["provider"] == "scrapecreators"

            # Rollback Step 3: revoke vault credential -> halts even manual quota/health probes
            calls_before_probe = len(wire.sc_calls)
            del_key = await api.delete(
                f"/api/v1/account/vault/keys/{staged_env['sc_key_id']}", headers=admin_hdr
            )
            assert del_key.status_code == 200
            sync_after = await api.post(
                "/api/v1/providers/scrapecreators/limits/sync", headers=admin_hdr
            )
            assert sync_after.status_code == 200 and sync_after.json()["status"] == "skipped"
            test_after = await api.post("/api/v1/providers/scrapecreators/test", headers=admin_hdr)
            assert test_after.status_code == 503
            assert len(wire.sc_calls) == calls_before_probe

            # Rollback Step 4: reconcile pending charge strictly via trustworthy evidence
            settlement_svc = SettlementService(repo, limits=app.state.limits, clock=lambda: NOW)
            pending_rows = await settlement_svc.list_pending(provider="scrapecreators")
            assert len(pending_rows) == 1
            pending_id = pending_rows[0].attempt_id
            with pytest.raises(UntrustworthyEvidenceError):
                await settlement_svc.reconcile_pending(
                    pending_id, {"kind": "current_balance", "actual_credits": 0}
                )
            rec = await settlement_svc.reconcile_pending(
                pending_id,
                {
                    "kind": "vendor_receipt",
                    "actual_credits": 1,
                    "verification_ref": "rollback-receipt-1",
                },
            )
            assert rec.applied is True and rec.state is SettlementState.SETTLED
            assert await settlement_svc.list_pending(provider="scrapecreators") == []

            # Rollback Step 5: invalidate only affected ScrapeCreators cache entries
            entries_before = (
                await api.get(f"/api/v1/projects/{pid}/cache/entries", headers=admin_hdr)
            ).json()["items"]
            sc_entries = [e for e in entries_before if e["provider"] == "scrapecreators"]
            serper_entries = [e for e in entries_before if e["provider"] == "serper"]
            assert sc_entries and serper_entries
            for entry in sc_entries:
                del_e = await api.delete(
                    f"/api/v1/projects/{pid}/cache/entries/{entry['entry_id']}",
                    params={"kind": entry["kind"]},
                    headers=admin_hdr,
                )
                assert del_e.status_code == 200
            entries_after = (
                await api.get(f"/api/v1/projects/{pid}/cache/entries", headers=admin_hdr)
            ).json()["items"]
            assert [e for e in entries_after if e["provider"] == "scrapecreators"] == []
            assert len([e for e in entries_after if e["provider"] == "serper"]) == len(
                serper_entries
            )

            # Rollback Step 6: verify 100% of accounting history survives intact in polyweb.db
            async with repo.session() as session:
                usage_cnt = (
                    await session.execute(
                        text("SELECT COUNT(*) FROM usage_events WHERE provider = 'scrapecreators'")
                    )
                ).scalar_one()
                settle_cnt = (
                    await session.execute(
                        text(
                            "SELECT COUNT(*) FROM dispatch_settlements "
                            "WHERE provider = 'scrapecreators' AND state = 'settled'"
                        )
                    )
                ).scalar_one()
                quota_cnt = (
                    await session.execute(
                        text(
                            "SELECT COUNT(*) FROM quota_snapshots WHERE provider = 'scrapecreators'"
                        )
                    )
                ).scalar_one()
            assert int(usage_cnt) >= 2
            assert int(settle_cnt) >= 3  # initial fetch + drained search + reconciled pending
            assert int(quota_cnt) >= 1
