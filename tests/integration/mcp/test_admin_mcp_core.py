"""Integration tests for Admin MCP HTTP auth, body limits, core tools, and policy filtering."""

import json
import os
from contextlib import AsyncExitStack, asynccontextmanager

import httpx
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from polyweb.configuration.config import get_settings
from polyweb.infrastructure.auth_asgi import MAX_PUBLIC_OPERATION_BODY_BYTES as _MAX_BODY
from polyweb.mcp import admin_auth as auth
from polyweb.mcp import admin_policy as pol
from polyweb.mcp import admin_server as srv
from polyweb.persistence.storage import SQLiteRepository
from polyweb.routers.api import create_app
from tests.fixtures.api_keys import issue_project_key
from tests.fixtures.auth import create_temp_user, temp_email


@asynccontextmanager
async def _mcp_session(app, url, hdr):
    async with (
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=url, headers=hdr) as hc,
        streamable_http_client(f"{url}/mcp", http_client=hc) as st,
        ClientSession(st[0], st[1]) as sess,
    ):
        yield sess


def _isolate_env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    keep = {"POLYWEB_AUTH_JWT_SECRET", "POLYWEB_PROVIDER_MOCK_URL"}
    for k in [k for k in os.environ if k.startswith("POLYWEB_") and k not in keep]:
        monkeypatch.delenv(k, raising=False)
    ev = {"POLYWEB_UPDATER_URL": "", "POLYWEB_UPDATER_HMAC_SECRET": ""}
    ev |= {"POLYWEB_ENCRYPTION_KEY": "amcp-k", "POLYWEB_ENCRYPTION_KEY_FILE": f"{tmp_path}/m"}
    for k, v in ev.items():
        monkeypatch.setenv(k, v)
    get_settings.cache_clear()


async def _login(api_tx, api_url, email, pw):
    async with httpx.AsyncClient(transport=api_tx, base_url=api_url) as ac:
        r = await ac.post("/auth/jwt/login", data={"username": email, "password": pw})
        assert r.status_code == 200
        tok = r.json()["access_token"]
        return tok, {"Authorization": f"Bearer {tok}"}


async def _check_http_guards(app, mcp_url, hdr, key):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=mcp_url) as c:
        h = await c.get("/health")
        assert h.status_code == 200 and h.json()["status"] == "ok"
        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
        for hs in ({}, {"Authorization": "Bearer invalid"}, key.headers()):
            res = await c.post("/mcp", headers=hs, json=init)
            assert res.status_code == 401 and res.headers["www-authenticate"] == "Bearer"
        big = await c.post("/mcp", headers=hdr, content=b"x" * (_MAX_BODY + 1))
        assert big.status_code == 413 and big.json() == {"detail": "request body is too large"}


async def test_admin_mcp_http_e2e(tmp_path, auth_secret, monkeypatch):
    del auth_secret
    _isolate_env(tmp_path, monkeypatch)
    api_url, mcp_url, pw = "http://127.0.0.1:8201", "http://127.0.0.1:8000", "AdminPass123!"
    ns = ("whoami", "get_system_health", "list_project_permission_catalog")
    async with AsyncExitStack() as stack:
        stack.callback(get_settings.cache_clear)

        async def _open(cfg):
            rt = srv.create_admin_runtime(cfg)
            app = auth.build_admin_http_app(srv.create_admin_server(cfg, runtime=rt), rt)
            await stack.enter_async_context(app.router.lifespan_context(app))
            return app

        repo = await SQLiteRepository.open(tmp_path / "admin-mcp.db")
        stack.push_async_callback(repo.close)
        api_app = create_app([], repository=repo)
        await stack.enter_async_context(api_app.router.lifespan_context(api_app))
        api_tx = httpx.ASGITransport(app=api_app)
        adm = await create_temp_user(repo, temp_email("amcp"), system_admin=True, password=pw)
        u2 = await create_temp_user(repo, temp_email("amcp2"), system_admin=False, password=pw)
        key = await issue_project_key(repo, prefix="amcp")
        tok1, hdr = await _login(api_tx, api_url, adm.email, pw)
        _, hdr2 = await _login(api_tx, api_url, u2.email, pw)
        monkeypatch.setenv("POLYWEB_ADMIN_TOKEN", tok1)
        app = await _open(srv.AdminMcpConfig(api_url, http_only=True, transport=api_tx))
        await _check_http_guards(app, mcp_url, hdr, key)
        async with _mcp_session(app, mcp_url, hdr) as s:
            init = await s.initialize()
            assert init.serverInfo.name == "polyweb-admin"
            t_names = {t.name for t in (await s.list_tools()).tools}
            assert t_names == {"admin_discover", "admin_read", "admin_write", "admin_destructive"}
            disc = await s.call_tool("admin_discover", {"domain": "auth"})
            assert disc.isError is not True and disc.structuredContent["count"] == 1
            rs = [await s.call_tool("admin_read", {"action": n}) for n in ns]
            assert all(r.isError is not True for r in rs)
            me, hl, ct = (json.loads(r.content[0].text) for r in rs)
            assert me["user"]["email"] == adm.email and me["access"]["permissions"]
            assert hl == {"status": "ok"} and ct["permissions"] and ct["presets"]
            assert "\n" not in rs[0].content[0].text and rs[0].structuredContent == me
        async with _mcp_session(app, mcp_url, hdr2) as s2:
            await s2.initialize()
            r2 = await s2.call_tool("admin_read", {"action": "whoami"})
            assert r2.isError is not True
            me2 = json.loads(r2.content[0].text)
            assert me2["user"]["email"] == u2.email
            assert me2["access"]["permissions"] == ["project.create"]

        def _extra(s, _rt, p):
            kw = {"name": "m", "title": "M", "toolset": pol.AdminToolset.AUTH}

            @srv.register_admin_tool(s, p, **kw, safety=pol.ToolSafety.WRITE, description="W")
            async def mutate_auth(ctx: auth.McpContext) -> dict[str, bool]:
                return {"ok": ctx is not None}

        ro = pol.AdminMcpPolicy(read_only=True, toolsets=frozenset({pol.AdminToolset.AUTH}))
        f_kw = {
            "http_only": True,
            "transport": api_tx,
            "policy": ro,
            "tool_registrars": (_extra,),
            "tool_mode": pol.AdminToolMode.DIRECT,
        }
        f_app = await _open(srv.AdminMcpConfig(api_url, **f_kw))
        async with _mcp_session(f_app, mcp_url, hdr) as fs:
            await fs.initialize()
            assert {t.name for t in (await fs.list_tools()).tools} == {"whoami"}
