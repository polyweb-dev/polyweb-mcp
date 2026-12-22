"""Unit tests for Admin MCP policy, errors, schema normalization, auth, middleware, and CLI."""

import json
import os
from types import SimpleNamespace as _NS
from uuid import uuid4

import httpx
import pytest
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import BaseModel, Field, SecretStr

from polyweb.infrastructure import auth_asgi as asgi
from polyweb.infrastructure import client_credentials as creds
from polyweb.mcp import admin_auth as auth
from polyweb.mcp import admin_policy as pol
from polyweb.mcp import admin_server as srv
from polyweb.models.client import ClientErrorCode, ClientErrorPayload, ProfileConfig, StoredSession
from polyweb.models.users import UserAccount
from polyweb.services.api_client import PolywebClientError

_KEY = "fs_live_adminkeytest_" + "k" * 32
_JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyIn0.signature123"
_JWT2 = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyMiJ9.signature456"
_URL = "http://127.0.0.1:8001"


def _acct(*, active=True, email="admin@example.com"):
    return UserAccount(id=uuid4(), email=email, is_active=active, is_verified=True)


def _ctx(state):
    return _NS(request_context=_NS(request=_NS(scope={"state": state})))


async def _asgi_call(app, method, path, headers, chunks):
    it, sent = iter(chunks), []

    async def recv():
        chunk = next(it, None)
        return {"type": "http.request", "body": chunk or b"", "more_body": chunk is not None}

    async def send(msg):
        sent.append(msg)

    await app({"type": "http", "method": method, "path": path, "headers": headers}, recv, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return start["status"], dict(start.get("headers", ())), body


def _mock_transport(seen):
    routes = {"/api/v1/system/access": {"rollout_state": "strict", "permissions": ["p"]}}
    routes["/api/v1/permissions/project-catalog"] = {"permissions": [], "presets": []}

    def _h(req):
        if req.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        seen.append(tok := req.headers.get("authorization", ""))
        if req.url.path == "/users/me" and tok in {f"Bearer {_JWT}", "Bearer inactive"}:
            u = _acct(active=tok.endswith(_JWT)).model_dump(mode="json")
            return httpx.Response(200, json=u)
        if tok == f"Bearer {_JWT}" and req.url.path in routes:
            return httpx.Response(200, json=routes[req.url.path])
        return httpx.Response(401, json={"detail": "nope"})

    return httpx.MockTransport(_h)


def test_policy_toolsets_annotations_and_confirm():
    ts, sf, pc = pol.AdminToolset, pol.ToolSafety, pol.AdminMcpPolicy
    ro = pc(read_only=True, allow_secret_writes=True)
    assert pc().allows(ts.VAULT, sf.DESTRUCTIVE) and not pc().allows(ts.VAULT, sf.SECRET_WRITE)
    assert pc(allow_secret_writes=True).allows(ts.VAULT, sf.SECRET_WRITE)
    assert ro.allows(ts.SYSTEM, sf.READ)
    assert not pc(allow_destructive=False).allows(ts.PROJECTS, sf.DESTRUCTIVE)
    assert not any(ro.allows(ts.SYSTEM, s) for s in (sf.WRITE, sf.DESTRUCTIVE, sf.SECRET_WRITE))
    assert not pc().allows("auth", sf.READ) and not pc().allows(ts.AUTH, "read")
    sc = pc(toolsets=frozenset({ts.AUTH}))
    assert sc.allows(ts.AUTH, sf.READ) and not sc.allows(ts.VAULT, sf.READ)
    assert not pc(toolsets=frozenset()).allows(ts.AUTH, sf.READ)
    assert pol.parse_toolsets(None) is None
    assert pol.parse_toolsets(" Auth , PROJECTS ") == frozenset({ts.AUTH, ts.PROJECTS})
    for bad in ("", "  ", "auth,", ",auth", "auth,,projects", "bogus"):
        with pytest.raises(ValueError):
            pol.parse_toolsets(bad)
    for s, w in ((sf.READ, (1, 0, 1)), (sf.WRITE, (0, 0, 0)), (sf.DESTRUCTIVE, (0, 1, 0))):
        a = pol.tool_annotations("T", s)
        got = (a.readOnlyHint, a.destructiveHint, a.idempotentHint, a.openWorldHint)
        assert got == (*map(bool, w), False)
    ov = pol.tool_annotations("T", sf.SECRET_WRITE, idempotent=True, open_world=True)
    assert not ov.readOnlyHint and not ov.destructiveHint and ov.idempotentHint and ov.openWorldHint
    pol.require_confirm(True, "delete key")
    for bad_c in (False, None, 1, "true"):
        with pytest.raises(pol.AdminMcpError) as exc:
            pol.require_confirm(bad_c, "delete key")
        assert json.loads(str(exc.value))["code"] == "confirmation_required"


async def test_errors_redaction_and_schema_normalization():
    d = f"x {_KEY}\nBearer sec {_JWT}"
    err = pol.AdminMcpError(ClientErrorCode.FORBIDDEN, d, status_code=403)
    body = json.loads(str(err))
    ks = {"code", "detail", "status_code", "provider", "retryable", "retry_after_s", "trace_id"}
    assert "\n" not in str(err) and set(body) == ks
    assert all(s not in body["detail"] for s in (_KEY, "sec", _JWT))
    kw = {"code": ClientErrorCode.RATE_LIMITED, "detail": "slow", "status_code": 429}
    kw |= {"provider": "exa", "retryable": True, "retry_after_s": 7, "trace_id": "a" * 32}

    class _Req(BaseModel):
        count: int = Field(gt=0)
        secret: str

    async def _catch(obj):
        async def _go() -> None:
            raise obj if isinstance(obj, Exception) else obj()

        with pytest.raises(pol.AdminMcpError) as ex:
            await pol.translate_admin_call(_go)
        return ex.value

    e_ce = await _catch(PolywebClientError(ClientErrorPayload(**kw)))
    e_ve = await _catch(lambda: _Req.model_validate({"count": -1, "secret": _KEY}))
    e_cs, e_va = [await _catch(e) for e in (creds.CredentialStoreError("p"), ValueError(_KEY))]
    assert e_ce.payload["retry_after_s"] == 7 and e_ce.__context__ is None
    assert e_ve.payload["detail"] == "invalid input parameters" and e_ve.__context__ is None
    assert _KEY not in str(e_ve) + str(e_va) and e_cs.payload["code"] == "unauthenticated"
    assert pol.serialize_result([_acct(), {"s": SecretStr("x")}])[1] == {"s": "[REDACTED]"}
    it, ra, rb = {"$ref": "#/$defs/Item"}, {"$ref": "#/$defs/A"}, {"$ref": "#/$defs/B"}
    props = {"a": it | {"default": "x", "description": "d"}, "b": {"anyOf": [it]}}
    out = pol.inline_schema_refs({"$defs": {"Item": {"type": "string"}}, "properties": props})
    d0 = json.dumps(out)
    assert '"$ref"' not in d0 and '"$defs"' not in d0 and out["properties"]["a"]["default"] == "x"
    b1 = ({"$defs": {"A": ra}, "x": ra}, {"$defs": {"A": rb, "B": ra}, "x": ra}, {"$defs": []})
    for bad in (*b1, {"x": {"$ref": "#/$defs/Missing"}}, {"x": {"$ref": "https://x/s.json"}}):
        with pytest.raises(ValueError):
            pol.inline_schema_refs(bad)

    def _reg(s, _rt, p):
        rw = {"name": "put_secret", "title": "Put", "toolset": pol.AdminToolset.VAULT}
        rw |= {"safety": pol.ToolSafety.SECRET_WRITE, "description": "  A\n  B."}

        @srv.register_admin_tool(s, p, **rw)
        async def put_secret(arg: _Req, ctx: auth.McpContext) -> dict[str, int]:
            return {"count": arg.count} if ctx is not None else {}

    mk, cfg_t, dm = srv.create_admin_server, srv.AdminMcpConfig, pol.AdminToolMode.DIRECT
    s1 = mk(cfg_t(tool_registrars=(_reg,), tool_mode=dm))
    assert "put_secret" not in {t.name for t in await s1.list_tools()}
    p_sw = pol.AdminMcpPolicy(allow_secret_writes=True)
    tools = {
        t.name: t
        for t in await mk(cfg_t(policy=p_sw, tool_registrars=(_reg,), tool_mode=dm)).list_tools()
    }
    ps, ps_s = tools["put_secret"], json.dumps(tools["put_secret"].inputSchema)
    assert '"$ref"' not in ps_s and '"$defs"' not in ps_s and '"title"' not in ps_s
    assert ps.outputSchema is None and ps.description == "A\nB."
    assert "ctx" not in ps.inputSchema.get("properties", {})
    assert "ctx" not in tools["whoami"].inputSchema.get("properties", {})
    assert tools["whoami"].annotations and tools["whoami"].annotations.readOnlyHint is True


async def test_runtime_validation_http_isolation_and_stdio(tmp_path):
    seen, user = [], _acct()
    cfg_dir = tmp_path / "cfg"
    tx, st = _mock_transport(seen), creds.FileCredentialStore(cfg_dir)
    for bad_t in (0, -1.0, True, float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError):
            auth.AdminMcpRuntime(_URL, timeout=bad_t)
    env = {"POLYWEB_ADMIN_TOKEN": "super_secret_env_tok"}
    rt = auth.AdminMcpRuntime(_URL, http_only=True, credential_store=st, environ=env, transport=tx)
    cfg_sec = srv.AdminMcpConfig(_URL, environ=env)
    assert "super_secret_env_tok" not in repr(rt) and "super_secret_env_tok" not in repr(cfg_sec)
    with pytest.raises(ValueError, match="http_only"):
        auth.build_admin_http_app(srv.create_admin_server(), auth.AdminMcpRuntime(_URL))
    async with httpx.AsyncClient(base_url=_URL, transport=tx) as hc:
        v = auth.verify_admin_token
        assert [await v(b, rt, hc) for b in ("", "a b", "ä", _KEY)] == [None] * 4
        assert seen == [] and (await v(_JWT, rt, hc)) is not None
        assert [await v(t, rt, hc) for t in ("inactive", "bad")] == [None] * 2
    for b_ctx in (None, _ctx({}), _ctx({"admin_account": user, "admin_token": SecretStr(_KEY)})):
        with pytest.raises(pol.AdminMcpError):
            async with auth.open_admin_client(b_ctx, rt):
                pass
    seen.clear()
    g_ctx = _ctx({"admin_account": user, "admin_token": SecretStr(_JWT)})
    async with auth.open_admin_client(g_ctx, rt) as adm:
        assert (await adm.api.whoami()).email == user.email
    assert seen == [f"Bearer {_JWT}"]
    st.upsert_profile(ProfileConfig(name="ops", api_url=_URL))
    st.save_session("ops", StoredSession(access_token=SecretStr(_JWT)))
    env_dir = {"POLYWEB_CONFIG_DIR": str(cfg_dir)}
    cp = srv.AdminMcpConfig(
        _URL, profile_name="ops", environ=env_dir, transport=tx, tool_mode=pol.AdminToolMode.DIRECT
    )
    ns = ("whoami", "get_system_health", "list_project_permission_catalog")
    rs = [await srv.create_admin_server(cp).call_tool(n, {}) for n in ns]
    me, hl, ct = (r[1] if isinstance(r, tuple) else r for r in rs)
    assert me["user"]["email"] == user.email and hl == {"status": "ok"} and "permissions" in ct
    assert "\n" not in rs[0][0][0].text
    ek = {"POLYWEB_ADMIN_TOKEN": _KEY}
    ck = srv.AdminMcpConfig(
        _URL, credential_store=st, environ=ek, transport=tx, tool_mode=pol.AdminToolMode.DIRECT
    )
    with pytest.raises(ToolError, match="unauthenticated"):
        await srv.create_admin_server(ck).call_tool("whoami", {})


async def test_middleware_auth_routes_and_streaming_body_cap():
    user, hits, replayed = _acct(), [], []

    async def _in(scope, recv, send):
        hits.append(scope["type"])
        if scope["type"] != "http":
            return
        parts, more = [], True
        while more:
            ev = await recv()
            parts.append(ev.get("body", b""))
            more = bool(ev.get("more_body", False))
        replayed.append(b"".join(parts))
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def _ver(t):
        if t == "boom":
            raise RuntimeError("boom")
        return user if t == _JWT else None

    mw = auth.AdminBearerMiddleware(_in, verify_token=_ver)
    await mw({"type": "lifespan"}, _in, _in)
    auth_h = (b"authorization", f"Bearer {_JWT}".encode())
    st_dup, hdr_dup, _ = await _asgi_call(mw, "POST", "/mcp", [auth_h, auth_h], [b"{}"])
    assert st_dup == 401 and hdr_dup[b"www-authenticate"] == b"Bearer"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=mw), base_url=_URL) as hc:
        bad_h = ({}, {"Authorization": "Basic x"}, {"Authorization": f"Bearer {_KEY}"})
        bad_h = (*bad_h, {"Authorization": "Bearer boom"}, {"Cookie": f"access_token={_JWT}"})
        for hs in bad_h:
            r = await hc.post("/mcp", headers=hs)
            assert r.status_code == 401 and r.headers["www-authenticate"] == "Bearer"
        rts = (("HEAD", "/health"), ("GET", "/health/"), ("OPTIONS", "/mcp"), ("GET", "/unknown"))
        for m, p in rts:
            assert (await hc.request(m, p)).status_code == 401
        assert (await hc.request("GET", "/health", content=b"x" * 5000)).status_code == 413
    half = b"x" * (asgi.MAX_PUBLIC_OPERATION_BODY_BYTES // 2 + 1)
    assert (await _asgi_call(mw, "POST", "/mcp", [auth_h], [half, half]))[0] == 413
    spoof = [auth_h, (b"content-length", b"5")]
    assert (await _asgi_call(mw, "POST", "/mcp", spoof, [half, half]))[0] == 413
    st_ok, _, body_ok = await _asgi_call(mw, "POST", "/mcp", [auth_h], [b"ab", b"cd", b"ef"])
    assert st_ok == 200 and body_ok == b"ok" and replayed == [b"abcdef"]
    assert hits == ["lifespan", "http"]


async def test_http_app_health_lifespan_and_cookie_isolation():
    cookies_seen = []

    def _h(req):
        cookies_seen.append(req.headers.get("cookie"))
        is_a = req.headers.get("authorization") == f"Bearer {_JWT}"
        u = _acct(email="a@example.com" if is_a else "b@example.com").model_dump(mode="json")
        hdrs = {"set-cookie": "session_id=secretA; Path=/"} if is_a else {}
        return httpx.Response(200, json=u, headers=hdrs)

    cfg = srv.AdminMcpConfig(
        _URL, http_only=True, host="0.0.0.0", transport=httpx.MockTransport(_h)
    )
    rt = srv.create_admin_runtime(cfg)
    app = auth.build_admin_http_app(srv.create_admin_server(cfg, runtime=rt), rt)
    tx, url = httpx.ASGITransport(app=app), "http://admin.internal:8210"
    async with httpx.AsyncClient(transport=tx, base_url=url) as c:
        pre = await c.get("/health")
        assert pre.status_code == 503 and pre.json()["status"] == "starting"
        async with app.router.lifespan_context(app):
            ok = await c.get("/health")
            assert ok.status_code == 200 and ok.json()["status"] == "ok"
            init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
            r1 = await c.post("/mcp", headers={"Authorization": f"Bearer {_JWT}"}, json=init)
            r2 = await c.post("/mcp", headers={"Authorization": f"Bearer {_JWT2}"}, json=init)
            assert r1.status_code != 421 and r2.status_code != 421
    assert cookies_seen == [None, None] and rt._cell == []


def test_cli_config_env_host_and_stderr_redaction(tmp_path, monkeypatch, capsys):
    for k in [k for k in os.environ if k.startswith("POLYWEB_")]:
        monkeypatch.delenv(k, raising=False)
    pdir = tmp_path / "prof-cfg"
    creds.FileCredentialStore(pdir).upsert_profile(ProfileConfig(name="default", api_url=_URL))
    p_stdio, c_stdio = srv._cli_cfg([], {"POLYWEB_CONFIG_DIR": str(pdir)})
    assert p_stdio is None and c_stdio.api_url == _URL and not c_stdio.http_only
    http_env = {"POLYWEB_ADMIN_MCP_TRANSPORT": "streamable-http", "POLYWEB_API_URL": _URL}
    http_env |= {"POLYWEB_ADMIN_MCP_HOST": "0.0.0.0", "POLYWEB_ADMIN_MCP_PORT": "8210"}
    http_env |= {"POLYWEB_ADMIN_MCP_READ_ONLY": "1", "POLYWEB_ADMIN_MCP_ALLOW_DESTRUCTIVE": "0"}
    http_env |= {"POLYWEB_ADMIN_MCP_ALLOW_SECRET_WRITES": "yes", "POLYWEB_ADMIN_MCP_STATELESS": "1"}
    http_env |= {"POLYWEB_ADMIN_MCP_TOOLSETS": "auth,system", "POLYWEB_ADMIN_TOKEN": "no_attach"}
    http_env |= {"POLYWEB_ADMIN_MCP_MODE": "direct"}
    p_http, c_http = srv._cli_cfg([], http_env)
    assert p_http == 8210 and c_http.host == "0.0.0.0" and c_http.http_only and c_http.environ == {}
    assert c_http.tool_mode is pol.AdminToolMode.DIRECT
    assert c_stdio.tool_mode is pol.AdminToolMode.PROGRESSIVE
    assert c_http.stateless_http and c_http.policy.read_only and not c_http.policy.allow_destructive
    exp_ts = frozenset({pol.AdminToolset.AUTH, pol.AdminToolset.SYSTEM})
    assert c_http.policy.allow_secret_writes and c_http.policy.toolsets == exp_ts
    s_http, s_def = srv.create_admin_server(c_http), srv.create_admin_server()
    assert s_http.settings.host == "0.0.0.0" and s_http.settings.transport_security is None
    assert s_def.settings.host == "127.0.0.1" and s_def.settings.transport_security is not None
    with pytest.raises(ValueError):
        srv._cli_cfg([], http_env | {"POLYWEB_ADMIN_MCP_READ_ONLY": "maybe"})
    with pytest.raises(ValueError):
        srv._cli_cfg([], http_env | {"POLYWEB_ADMIN_MCP_MODE": "bogus"})
    with pytest.raises(ValueError):
        srv._cli_cfg([], http_env | {"POLYWEB_PROFILE": "ops"})
    monkeypatch.setenv("POLYWEB_CONFIG_DIR", str(tmp_path / "empty-cfg"))
    h, ru = "--transport streamable-http", "http://remote.example.com:8001"
    c1 = f"{h} --api-url {_URL} --port 8210 --profile ops|{h} --api-url {_URL}|{h} --port 8210"
    c2 = f"{h} --api-url {_URL} --port 70000|--api-url {ru}|--api-url {_URL} --toolsets bad"
    empty_f = (
        ["--api-url", ""],
        ["--api-url", _URL, "--host", ""],
        ["--api-url", _URL, "--host", "  "],
    )
    empty_f = (*empty_f, ["--api-url", _URL, "--port", ""], ["--api-url", _URL, "--port", "  "])
    empty_f = (
        *empty_f,
        ["--api-url", _URL, "--transport", ""],
        ["--api-url", _URL, "--transport", "  "],
    )
    for av in (*[c.split() for c in f"{c1}|{c2}".split("|")], *empty_f):
        with pytest.raises(SystemExit) as ex:
            srv.main(av)
        assert ex.value.code == 2 and capsys.readouterr().err
    for av, want in (
        (["--token", "fs_live_secret123"], "invalid command arguments"),
        (["--api-url", _URL, "--toolsets", "fs_live_secret123"], "[REDACTED]"),
    ):
        with pytest.raises(SystemExit) as ex:
            srv.main(av)
        err_out = capsys.readouterr().err
        assert ex.value.code == 2 and "fs_live_secret123" not in err_out and want in err_out
    ran = []

    async def _fake_stdio(self):
        ran.append(self.name)

    monkeypatch.setattr(srv.FastMCP, "run_stdio_async", _fake_stdio)
    srv.main(["--api-url", ru, "--allow-insecure-http", "--read-only", "--toolsets", "auth"])
    assert ran == ["polyweb-admin"]
