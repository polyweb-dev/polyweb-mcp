"""Unit tests for Admin MCP policy, errors, schema normalization, auth, and CLI."""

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
_URL = "http://127.0.0.1:8001"


def _acct(*, active=True):
    return UserAccount(id=uuid4(), email="admin@example.com", is_active=active, is_verified=True)


async def test_policy_errors_and_schema_normalization():
    ts, sf, pc = pol.AdminToolset, pol.ToolSafety, pol.AdminMcpPolicy
    ro = pc(read_only=True, allow_secret_writes=True)
    assert pc().allows(ts.VAULT, sf.DESTRUCTIVE) and not pc().allows(ts.VAULT, sf.SECRET_WRITE)
    assert pc(allow_secret_writes=True).allows(ts.VAULT, sf.SECRET_WRITE)
    assert ro.allows(ts.SYSTEM, sf.READ)
    assert not any(ro.allows(ts.SYSTEM, s) for s in (sf.WRITE, sf.DESTRUCTIVE, sf.SECRET_WRITE))
    assert not pc(allow_destructive=False).allows(ts.PROJECTS, sf.DESTRUCTIVE)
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
        with pytest.raises(pol.AdminMcpError) as ex:
            async with pol.translate_admin_errors():
                raise obj if isinstance(obj, Exception) else obj()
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
        rw = {"name": "put_secret", "title": "Put", "toolset": ts.VAULT}

        @srv.register_admin_tool(s, p, **rw, safety=sf.SECRET_WRITE, description="  A\n  B.")
        async def put_secret(arg: _Req, ctx: auth.McpContext) -> dict[str, int]:
            return {"count": arg.count} if ctx is not None else {}

    mk, cfg_t = srv.create_admin_server, srv.AdminMcpConfig
    assert "put_secret" not in {
        t.name for t in await mk(cfg_t(tool_registrars=(_reg,))).list_tools()
    }
    p_sw = pc(allow_secret_writes=True)
    tools = {t.name: t for t in await mk(cfg_t(policy=p_sw, tool_registrars=(_reg,))).list_tools()}
    ps, ps_s = tools["put_secret"], json.dumps(tools["put_secret"].inputSchema)
    assert '"$ref"' not in ps_s and '"$defs"' not in ps_s and ps.description == "A\nB."
    assert tools["whoami"].annotations and tools["whoami"].annotations.readOnlyHint is True


async def test_http_stdio_auth_middleware_and_cli(tmp_path, monkeypatch, capsys):
    seen, user, hits = [], _acct(), []
    routes = {"/api/v1/system/access": {"rollout_state": "strict", "permissions": ["p"]}}
    routes["/api/v1/permissions/project-catalog"] = {"permissions": [], "presets": []}

    def _ctx(state):
        return _NS(request_context=_NS(request=_NS(scope={"state": state})))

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

    tx, st = httpx.MockTransport(_h), creds.FileCredentialStore(tmp_path / "cfg")
    with pytest.raises(ValueError):
        auth.AdminMcpRuntime(_URL, timeout=0)
    env = {"POLYWEB_ADMIN_TOKEN": "leak"}
    rt = auth.AdminMcpRuntime(_URL, http_only=True, credential_store=st, environ=env, transport=tx)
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

    async def _in(*a):
        hits.append(a[0])

    async def _ver(t):
        if t == "boom":
            raise RuntimeError("boom")
        return user if t == _JWT else None

    mw = auth.AdminBearerMiddleware(_in, verify_token=_ver)
    await mw({"type": "lifespan"}, _in, _in)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=mw), base_url=_URL) as hc:
        for h in ("", "Basic x", f"Bearer {_KEY}", "Bearer boom"):
            r = await hc.post("/mcp", headers={"Authorization": h} if h else {})
            assert r.status_code == 401 and r.headers["www-authenticate"] == "Bearer"
        assert (await hc.request("GET", "/health", content=b"x" * 5000)).status_code == 413
        big = b"x" * (asgi.MAX_PUBLIC_OPERATION_BODY_BYTES + 1)
        ok_h = {"Authorization": f"Bearer {_JWT}"}
        assert (await hc.post("/mcp", headers=ok_h, content=big)).status_code == 413
    assert len(hits) == 1
    st.upsert_profile(ProfileConfig(name="ops", api_url=_URL))
    st.save_session("ops", StoredSession(access_token=SecretStr(_JWT)))
    cp = srv.AdminMcpConfig(_URL, profile_name="ops", credential_store=st, environ={}, transport=tx)
    ns = ("whoami", "get_system_health", "list_project_permission_catalog")
    rs = [await srv.create_admin_server(cp).call_tool(n, {}) for n in ns]
    me, hl, ct = (r[1] if isinstance(r, tuple) else r for r in rs)
    assert me["user"]["email"] == user.email and hl == {"status": "ok"} and "permissions" in ct
    ek = {"POLYWEB_ADMIN_TOKEN": _KEY}
    ck = srv.AdminMcpConfig(_URL, credential_store=st, environ=ek, transport=tx)
    with pytest.raises(ToolError, match="unauthenticated"):
        await srv.create_admin_server(ck).call_tool("whoami", {})
    for k in [k for k in os.environ if k.startswith("POLYWEB_")]:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("POLYWEB_CONFIG_DIR", str(tmp_path / "empty-cfg"))
    h, ru = "--transport streamable-http", "http://remote.example.com:8001"
    c1 = f"{h} --api-url {_URL} --port 8210 --profile ops|{h} --api-url {_URL}|{h} --port 8210"
    c2 = f"{h} --api-url {_URL} --port 70000|--api-url {ru}|--api-url {_URL} --toolsets bad"
    for av in (*[c.split() for c in f"{c1}|{c2}".split("|")], ["--api-url", ""]):
        with pytest.raises(SystemExit) as ex:
            srv.main(av)
        assert ex.value.code == 2 and capsys.readouterr().err
    hits.clear()
    monkeypatch.setattr(srv.FastMCP, "run_stdio_async", _in)
    srv.main(["--api-url", ru, "--allow-insecure-http", "--read-only", "--toolsets", "auth"])
    assert len(hits) == 1 and hits[0].name == "polyweb-admin"
