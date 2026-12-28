"""Integration tests for Admin MCP providers, routing, limits, settings, observability, and ops."""

import json
from contextlib import AsyncExitStack
from decimal import Decimal as D

import httpx

from polyweb.configuration.config import get_settings
from polyweb.configuration.provider_config import get_provider_configs
from polyweb.mcp import admin_auth, admin_server
from polyweb.persistence.storage import SQLiteRepository
from polyweb.routers.api import create_app
from tests.fixtures.auth import create_temp_user, temp_email
from tests.integration.mcp.test_admin_mcp_core import _isolate_env, _login, _mcp_session


async def test_admin_mcp_ops_e2e(tmp_path, auth_secret, monkeypatch):
    del auth_secret
    _isolate_env(tmp_path, monkeypatch)
    get_provider_configs.cache_clear()
    api, mcp, pw = "http://127.0.0.1:8201", "http://127.0.0.1:8000", "AdminPass123!"
    async with AsyncExitStack() as stack:
        stack.callback(get_settings.cache_clear)
        stack.callback(get_provider_configs.cache_clear)
        repo = await SQLiteRepository.open(tmp_path / "admin-mcp-ops.db")
        stack.push_async_callback(repo.close)
        api_app = create_app([], repository=repo)
        await stack.enter_async_context(api_app.router.lifespan_context(api_app))
        tx = httpx.ASGITransport(app=api_app)
        adm = await create_temp_user(repo, temp_email("opsadm"), system_admin=True, password=pw)
        usr = await create_temp_user(repo, temp_email("opsusr"), system_admin=False, password=pw)
        _, adm_h = await _login(tx, api, adm.email, pw)
        _, usr_h = await _login(tx, api, usr.email, pw)
        cfg = admin_server.AdminMcpConfig(api, http_only=True, transport=tx)
        rt = admin_server.create_admin_runtime(cfg)
        app = admin_auth.build_admin_http_app(admin_server.create_admin_server(cfg, runtime=rt), rt)
        await stack.enter_async_context(app.router.lifespan_context(app))

        async def _go(s, n, a, *, err=False):
            r = await s.call_tool(n, a)
            assert bool(r.isError) is err, f"{n}: {r.content}"
            t = r.content[0].text
            data = json.loads(t[t.index("{") :] if err else t)
            if not err:
                assert r.structuredContent == data
            return data

        async with _mcp_session(app, mcp, adm_h) as s:
            await s.initialize()
            assert len((await s.list_tools()).tools) == 93
            ex, br, cf = {"provider_id": "exa"}, {"provider_id": "brave"}, {"confirm": True}
            pid = (await _go(s, "create_project", {"body": {"name": "McpOps"}}))["id"]
            pj = {"project_id": pid}
            mq = {"billing_start": "2026-12-01", "billing_end": "2027-01-01", "allowance": "50"}
            assert len((await _go(s, "list_providers", {}))["items"]) >= 8
            assert (await _go(s, "get_provider", ex))["provider_id"] == "exa"
            for f in (False, True):
                up = await _go(s, "update_provider", ex | {"body": {"enabled": f}})
                assert up["enabled"] is f
            c0 = await _go(s, "reset_provider_circuit_breaker", ex, err=True)
            c1 = await _go(s, "reset_provider_circuit_breaker", ex | cf)
            assert c0["code"] == "confirmation_required" and c1["state"] == "closed"
            assert (await _go(s, "get_routing_config", {}))["max_attempts"] >= 1
            rc = await _go(s, "update_routing_config", {"body": {"max_attempts": 5}})
            r2 = await _go(s, "get_routing_config", {})
            assert rc["max_attempts"] == r2["max_attempts"] == 5
            assert await _go(s, "get_manual_quota", br) == {"manual_quota": None}
            ms = await _go(s, "set_manual_quota", br | {"body": mq | {"current_usage": "10"}})
            mg = await _go(s, "get_manual_quota", br)
            assert D(ms["remaining"]) == D(40) and D(mg["manual_quota"]["allowance"]) == D(50)
            d0 = await _go(s, "delete_manual_quota", br | {"confirm": False}, err=True)
            d1 = await _go(s, "delete_manual_quota", br | cf)
            assert d0["code"] == "confirmation_required" and d1 == {"deleted": True, **br}
            assert await _go(s, "get_manual_quota", br) == {"manual_quota": None}
            ret_a = pj | cf | {"body": {"data_class": "traces"}}
            rd = [("get_provider_limits", ex), ("get_system_settings", {})]
            rd += [("get_project_settings", pj), ("list_project_traces", pj)]
            rd += [("get_system_stats", {}), ("get_system_dashboard", {})]
            rd += [("run_project_retention", ret_a), ("get_system_version", {})]
            rd += [("get_system_update_plan", {"channel": "stable"})]
            lim, ss, ps, tr, st, db, rt_r, ver, pln = [await _go(s, n, a) for n, a in rd]
            assert lim["provider"] == "exa" and lim["auths"] and "revision" in ss
            assert ps["namespace"] == "projects" and tr["items"] == [] and "usage_totals" in st
            assert len(db["provider_limits"]) >= 8 and rt_r["deleted_rows"] == 0 and ver["version"]
            assert not pln["updater_configured"] and pln["installed"]["version"] == ver["version"]
            cm = await _go(s, "get_cache_metrics", {})
            assert (
                "total_lookups" in cm
                and (await _go(s, "purge_cache", {}, err=True))["code"] == "confirmation_required"
            )
            assert "purged_removed" in await _go(s, "purge_cache", cf)
        async with _mcp_session(app, mcp, usr_h) as s2:
            await s2.initialize()
            for tool in ("list_providers", "get_system_settings"):
                e = await _go(s2, tool, {}, err=True)
                assert e["code"] == "forbidden" and e["status_code"] == 403
