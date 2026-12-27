"""Integration tests for Admin MCP projects, vault, pools, bindings, routing, and API keys."""

import json
from contextlib import AsyncExitStack

import httpx

from polyweb.configuration.config import get_settings
from polyweb.mcp import admin_auth, admin_policy, admin_server
from polyweb.persistence.storage import SQLiteRepository
from polyweb.routers.api import create_app
from tests.fixtures.auth import create_temp_user, temp_email
from tests.integration.mcp.test_admin_mcp_core import _isolate_env, _login, _mcp_session


async def test_admin_mcp_projects_vault_e2e(tmp_path, auth_secret, monkeypatch):
    del auth_secret
    _isolate_env(tmp_path, monkeypatch)
    api, mcp, pw, sec = "http://127.0.0.1:8201", "http://127.0.0.1:8000", "AdminPass123!", "sk-e2e"
    async with AsyncExitStack() as stack:
        stack.callback(get_settings.cache_clear)
        repo = await SQLiteRepository.open(tmp_path / "admin-mcp-pv.db")
        stack.push_async_callback(repo.close)
        api_app = create_app([], repository=repo)
        await stack.enter_async_context(api_app.router.lifespan_context(api_app))
        tx = httpx.ASGITransport(app=api_app)
        p_sw = admin_policy.AdminMcpPolicy(allow_secret_writes=True)
        adm = await create_temp_user(repo, temp_email("pvadm"), system_admin=True, password=pw)
        usr = await create_temp_user(repo, temp_email("pvusr"), system_admin=False, password=pw)
        _, adm_h = await _login(tx, api, adm.email, pw)
        _, usr_h = await _login(tx, api, usr.email, pw)
        cfg = admin_server.AdminMcpConfig(api, http_only=True, transport=tx, policy=p_sw)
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
            assert len((await s.list_tools()).tools) == 101
            pid = (await _go(s, "create_project", {"body": {"name": "McpAlpha"}}))["id"]
            assert pid in [p["id"] for p in (await _go(s, "list_projects", {}))["items"]]
            vkb = {"provider_type": "exa", "label": "e1", "secret": sec}
            kid = (vk := await _go(s, "create_vault_key", {"body": vkb}))["id"]
            lid = (await _go(s, "create_key_pool", {"key_id": kid, "body": {"label": "p1"}}))["id"]
            bad = {"pool_id": lid, "body": {"rate": {"limit": 5}}}
            assert (await _go(s, "update_key_pool", bad, err=True))["code"] == "validation_error"
            pu = {"label": "p2", "rate": {"limit": 20, "window_seconds": 30}}
            pu |= {"budget": {"limit": "12.50", "period": "week"}}
            upd = await _go(s, "update_key_pool", {"pool_id": lid, "body": pu})
            asg = await _go(s, "assign_key_pool", {"pool_id": lid, "project_id": pid})
            bnds = (await _go(s, "list_project_bindings", {"project_id": pid}))["items"]
            assert sec not in json.dumps(vk) and upd["label"] == "p2" and upd["rate"] == pu["rate"]
            assert asg["project_id"] == pid and [b["credential_id"] for b in bnds] == [kid]
            ro_a = {"project_id": pid, "operation": "search", "body": {"strategy": "free_first"}}
            ro = await _go(s, "set_project_routing_order", ro_a)
            iss = await _go(s, "issue_project_api_key", {"project_id": pid, "body": {"label": "k"}})
            rv = {"project_id": pid, "key_id": iss["id"]}
            assert ro["search"]["strategy"] == "free_first" and iss["key"].startswith("fs_live_")
            c0 = await _go(s, "revoke_project_api_key", rv | {"confirm": False}, err=True)
            c1 = await _go(s, "revoke_project_api_key", rv | {"confirm": True})
            sc_k = await _go(
                s,
                "create_vault_key",
                {
                    "body": {
                        "provider_type": "scrapecreators",
                        "label": "sc1",
                        "secret": "sc_mock_e2e_123456",
                    }
                },
            )
            tm = await _go(s, "create_vault_team", {"body": {"label": "SC Team"}})
            assert tm["id"] in [x["id"] for x in (await _go(s, "list_vault_teams", {}))["items"]]
            asg_tm = await _go(
                s, "assign_vault_key_team", {"key_id": sc_k["id"], "team_pool_id": tm["id"]}
            )
            clr_tm = await _go(s, "clear_vault_key_team", {"key_id": sc_k["id"]})
            assert asg_tm["team_pool_id"] == tm["id"] and clr_tm["team_pool_id"] is None
            await _go(s, "delete_vault_key", {"key_id": sc_k["id"], "confirm": True})
            dp = await _go(s, "delete_key_pool", {"pool_id": lid, "confirm": True})
            dk = await _go(s, "delete_vault_key", {"key_id": kid, "confirm": True})
            ar = await _go(s, "archive_project", {"project_id": pid, "confirm": True})
            assert "One-time" in iss["warning"] and c0["code"] == "confirmation_required"
            assert c1 == {"revoked": True, **rv} and dp == {"deleted": True, "pool_id": lid}
            assert not dk["deleted_pools"] and ar["status"] == "archived"
        async with _mcp_session(app, mcp, usr_h) as s2:
            await s2.initialize()
            for tool in ("list_vault_keys", "list_system_projects"):
                e = await _go(s2, tool, {}, err=True)
                assert e["code"] == "forbidden" and e["status_code"] == 403
