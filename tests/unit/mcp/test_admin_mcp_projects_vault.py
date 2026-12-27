"""Unit tests for Admin MCP Projects, Members, API Keys, Vault, Pools, Bindings, and Routing."""

import inspect
import json
from functools import reduce
from operator import getitem
from uuid import uuid4

import httpx
import pytest
from mcp.server.fastmcp.exceptions import ToolError

from polyweb.infrastructure.client_credentials import FileCredentialStore
from polyweb.mcp.admin_policy import (
    AdminMcpError,
    AdminMcpPolicy,
    AdminToolset,
    ToolSafety,
    register_admin_tool,
)
from polyweb.mcp.admin_server import AdminMcpConfig, create_admin_server
from polyweb.mcp.admin_tools_projects import register_project_tools
from polyweb.mcp.admin_tools_vault import register_vault_tools

_URL, _TS = "http://127.0.0.1:8001", "2026-01-01T00:00:00Z"
_JWT, _RAW = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyIn0.sig", "fs_live_issuedsecret_" + "a" * 32
_CORE = {"whoami", "get_system_health", "list_project_permission_catalog"}
_SPEC_RAW = (
    "list_projects:p:R list_system_projects:p:R create_project:p:W archive_project:p:D "
    "get_project_access:p:R get_project_provider_owner:p:R transfer_project_provider_owner:p:D "
    "list_project_members:m:R add_project_member:m:W update_project_member:m:Wi "
    "bulk_update_project_members:m:Wi remove_project_member:m:D list_project_api_keys:k:R "
    "issue_project_api_key:k:S rotate_project_api_key:k:SD revoke_project_api_key:k:D "
    "list_vault_keys:v:R create_vault_key:v:S update_vault_key:v:Wi rotate_vault_key:v:SD "
    "delete_vault_key:v:D start_vault_key_oauth:v:Wo poll_vault_key_oauth:v:Wo "
    "get_vault_key_oauth_status:v:R disconnect_vault_key_oauth:v:Do list_vault_projects:v:R "
    "list_vault_teams:v:R create_vault_team:v:W assign_vault_key_team:v:Wi "
    "clear_vault_key_team:v:Wi "
    "list_key_pools:l:R create_key_pool:l:W get_key_pool:l:R update_key_pool:l:Wi "
    "delete_key_pool:l:D assign_key_pool:l:Wi unassign_key_pool:l:D copy_key_pool:l:W "
    "list_project_pools:b:R list_project_credentials:b:R get_project_providers:b:R "
    "list_project_bindings:b:R get_project_routing_order:r:R set_project_routing_order:r:Wi"
)
_SPEC = tuple(r.split(":") for r in _SPEC_RAW.split())
_ANN = {"R": "1010", "W": "0000", "Wi": "0010", "Wo": "0001", "D": "0100", "S": "0000"}
_ANN |= {"SD": "0100", "Do": "0101"}
_SEC = "tvly-live-secret-9999"


async def _call(s, name, **args):
    return res[1] if isinstance(res := await s.call_tool(name, args), tuple) else res


async def _err(s, name, *, secret=None, **args):
    with pytest.raises(ToolError) as exc:
        await _call(s, name, **args)
    e = exc.value
    if secret is not None:
        assert secret not in f"{e!r}{e.__cause__!r}{e.__context__!r}"
        assert isinstance(e.__cause__, AdminMcpError)
        assert e.__cause__.__cause__ is None and e.__cause__.__context__ is None
    return json.loads((raw := str(e))[raw.index("{") :])


async def _check_extra_safety():
    sf, ts = ToolSafety, AdminToolset.VAULT

    def _reg(s, _rt, p):
        for n, s1, s2 in (
            ("rw", sf.READ, sf.WRITE),
            ("rs", sf.READ, sf.SECRET_WRITE),
            ("ds", sf.DESTRUCTIVE, sf.SECRET_WRITE),
            ("bad_s", sf.READ, "destructive"),
        ):
            kw = {"name": n, "title": n, "toolset": ts, "safety": s1, "extra_safety": s2}

            @register_admin_tool(s, p, **kw, description=n)
            async def _f() -> dict[str, bool]:
                return {"ok": True}

    def _mk(**kw):
        cfg = AdminMcpConfig(policy=AdminMcpPolicy(**kw), tool_registrars=(_reg,))
        return create_admin_server(cfg)

    t_def = {t.name: t for t in await _mk().list_tools()}
    t_nd = {
        t.name: t for t in await _mk(allow_destructive=False, allow_secret_writes=True).list_tools()
    }
    t_all = {t.name: t for t in await _mk(allow_secret_writes=True).list_tools()}
    assert "rw" in t_def and not ({"rs", "ds", "bad_s"} & set(t_def))
    assert {"rw", "rs"} <= set(t_nd) and not ({"ds", "bad_s"} & set(t_nd))
    assert {"rw", "rs", "ds"} <= set(t_all) and "bad_s" not in t_all
    assert not t_all["rw"].annotations.readOnlyHint and not t_all["rw"].annotations.destructiveHint
    assert not t_all["rs"].annotations.readOnlyHint and not t_all["rs"].annotations.destructiveHint
    assert not t_all["ds"].annotations.readOnlyHint and t_all["ds"].annotations.destructiveHint


async def test_registration_policy_schemas_and_annotations():
    regs = (register_project_tools, register_vault_tools)
    p_sw = AdminMcpPolicy(allow_secret_writes=True)
    s_all = create_admin_server(AdminMcpConfig(policy=p_sw, tool_registrars=regs))
    tools = {t.name: t for t in await s_all.list_tools()}
    mgr = {t.name: t for t in s_all._tool_manager.list_tools()}
    assert len(_SPEC) == 44 and set(tools) == _CORE | {n for n, _, _ in _SPEC}
    for n, t in tools.items():
        raw, out_raw, d = json.dumps(t.inputSchema), json.dumps(t.outputSchema), t.description
        assert '"$ref"' not in raw and '"$defs"' not in raw and mgr[n].context_kwarg == "ctx"
        assert not mgr[n].fn_metadata.wrap_output
        assert '"$ref"' not in out_raw and '"$defs"' not in out_raw
        assert t.inputSchema.get("title") == f"{n}Arguments"
        assert t.outputSchema and t.outputSchema.get("title") == f"{n}Output"
        assert d and d == inspect.cleandoc(d) and "ctx" not in t.inputSchema.get("properties", {})
    hs = ("readOnly", "destructive", "idempotent", "openWorld")
    cf_schema = {"default": False, "title": "Confirm", "type": "boolean"}
    for n, _, c in _SPEC:
        a = tools[n].annotations
        assert a and tuple(getattr(a, f"{k}Hint") for k in hs) == tuple(x == "1" for x in _ANN[c])
        if "D" in c:
            assert tools[n].inputSchema["properties"]["confirm"] == cf_schema
    assert tools["list_project_api_keys"].annotations.title == "List Project API Keys"
    assert tools["start_vault_key_oauth"].annotations.title == "Start Vault Key OAuth"
    sw = {"issue_project_api_key", "rotate_project_api_key", "create_vault_key", "rotate_vault_key"}
    nd_w = set(tools) - {n for n, _, c in _SPEC if "D" in c}
    ro_w, ts_w = _CORE | {n for n, _, c in _SPEC if c == "R"}, {"list_project_permission_catalog"}
    ts_w |= {n for n, g, c in _SPEC if g in "pv" and "S" not in c}
    tset = frozenset({AdminToolset.PROJECTS, AdminToolset.VAULT})
    assert sw == {n for n, _, c in _SPEC if "S" in c}
    assert {"issue_project_api_key", "create_vault_key"} <= nd_w
    ps = ({}, {"allow_destructive": False, "allow_secret_writes": True})
    ps = (*ps, {"read_only": True, "allow_secret_writes": True}, {"toolsets": tset})
    for kw, want in zip(ps, (set(tools) - sw, nd_w, ro_w, ts_w), strict=True):
        s_pol = create_admin_server(
            AdminMcpConfig(policy=AdminMcpPolicy(**kw), tool_registrars=regs)
        )
        assert {t.name for t in await s_pol.list_tools()} == want
    await _check_extra_safety()


async def _check_prehandler_and_strict_confirm(s, pj, ky, pl, cf, seen):
    n_pre = len(seen)
    bad_inputs = (
        ("create_vault_key", {"body": {"provider_type": "exa", "secret": _SEC}}),
        (
            "create_vault_key",
            {
                "body": {
                    "provider_type": "parallel",
                    "label": "o",
                    "auth_mode": "oauth",
                    "secret": _SEC,
                }
            },
        ),
        (
            "create_vault_key",
            {"body": {"provider_type": "exa", "label": "e", "secret": _SEC + "x" * 4100}},
        ),
        ("create_vault_key", {"body": _SEC}),
        ("create_vault_key", {"body": "9" * 5000}),
        ("create_vault_key", {"body": "[" * 20000 + "]" * 20000}),
        ("rotate_vault_key", ky | cf | {"body": {"secret": _SEC}}),
        ("rotate_vault_key", cf | {"body": {"expected_generation": 1, "secret": _SEC}}),
        (
            "set_project_routing_order",
            pj | {"operation": "bogus", "body": {"strategy": "free_first"}},
        ),
        ("update_key_pool", pl | {"body": {"budget": {"period": "day"}}}),
    )
    for name, args in bad_inputs:
        ep = await _err(s, name, secret=_SEC, **args)
        assert ep["code"] == "validation_error" and ep["detail"].startswith(
            "invalid input parameters"
        )
    ep_extra = await _err(s, "list_vault_teams", secret=_SEC, bogus_arg=_SEC)
    assert (
        ep_extra["code"] == "validation_error"
        and "unexpected argument(s): bogus_arg" in ep_extra["detail"]
    )
    for bad_c in (1, 0, "true", "yes", "on", None):
        for name, base in (
            ("archive_project", pj),
            ("delete_vault_key", ky),
            ("delete_key_pool", pl),
            ("rotate_vault_key", ky | {"body": {"expected_generation": 1, "secret": _SEC}}),
        ):
            ep = await _err(s, name, secret=_SEC, **(base | {"confirm": bad_c}))
            assert ep["code"] == "validation_error" and "confirm" in ep["detail"]
    assert len(seen) == n_pre


async def test_all_40_tools_confirm_and_paired_guards(tmp_path):
    p, a, u, k, lp, b = (str(uuid4()) for _ in range(6))
    pj, ky, pl, cf = {"project_id": p}, {"key_id": k}, {"pool_id": lp}, {"confirm": True}
    pu, pk = pj | {"user_id": u}, pj | ky
    r60, op = {"limit": 10, "window_seconds": 60}, {"providers": [], "not_allowed": []}
    ac, e1 = {"status": "active", "created_at": _TS}, {"provider_type": "exa", "label": "e1"}
    c0 = e1 | {"id": k, "auth_mode": "api_key", "status": "active", "generation": 1}
    p0 = e1 | {"rate": r60, "operations": ["search"], "operation_limits": None, "budget": None}
    pr = ac | {"id": p, "account_id": a, "name": "A", "slug": "a", "created_by": u, "version": 1}
    mm = pj | {"user_id": u, "email": "a@x.co", "status": "active", "roles": [], "version": 1}
    ak = pj | ac | {"id": k, "label": "ci", "prefix": "fs_live_x", "created_by": u, "scopes": []}
    vk = ac | c0 | {"capacity": r60, "overcommit": True, "pool_count": 1}
    kpr = pj | p0 | {"id": lp, "credential_id": k, "budget_used_usd": 0.0}
    pp = p0 | {"pool_id": lp, "key_label": "e1", "owner": {"user_id": u}, "budget_used": 0.0}
    pc = c0 | {"owner_scope": "project", "can_manage": True, "permitted_operations": ["search"]}
    bd = pj | {"id": b, "credential_id": k, "route_label": "r1", "version": 1}
    ak["expires_at"], bd["enabled_operations"] = None, ["search"]
    vk["contention_mode"], pp["overcommit"] = "equal", True
    od = {"revision": 2, "search": op | {"strategy": "free_first"}, "fetch": op}
    bp, bv, iss, own, seen = f"/projects/{p}", "/account/vault", ak | {"key": _RAW}, [], []
    bk, bl = f"{bv}/keys/{k}", f"{bv}/pools/{lp}"
    ov = {"user_code": "A-1", "verification_uri": "https://x.t", "interval": 5, "expires_in": 9}
    rt = {f"{bp}/archive": pr | {"status": "archived"}, f"{bp}/pools": [pp], f"{bp}/bindings": [bd]}
    rt |= {f"{bp}/access": pj | {"permissions": [], "roles": [], "policy_revision": 1}}
    rt |= {f"{bp}/provider-owner": {"user_id": u, "unassigned_pools": []}, f"{bp}/members": mm}
    rt |= {f"{bp}/members/{u}": mm, f"{bp}/members/bulk": [mm], f"{bp}/api-keys": ak}
    rt |= {f"{bv}/keys": vk, bk: vk, f"{bk}/rotate": vk | {"generation": 2}, f"{bk}/pools": kpr}
    rt |= {f"{bk}/oauth/poll": {"credential_id": k, "status": "pending"}, bl: kpr}
    rt |= {f"{bk}/oauth": {"credential_id": k, "status": "disconnected"}, f"{bl}/assign": kpr}
    tm = {
        "id": lp,
        "provider_type": "scrapecreators",
        "pool_key": "team:a",
        "label": "Team A",
        "credential_ids": [k],
    }
    rt |= {f"{bv}/projects": [{"id": p, "name": "A", "available_providers": ["exa"]}]}
    rt |= {f"{bv}/teams": tm, f"{bk}/team": vk | {"team_pool_id": lp, "team_pool_label": "Team A"}}
    rt |= {f"{bl}/unassign": kpr | {"project_id": None}, f"{bl}/copy": kpr | {"label": "c"}}
    rt |= {f"{bp}/credentials": [pc], f"{bp}/routing/order": od, f"{bp}/routing/order/search": od}
    rt |= {f"{bp}/providers": pj | {"providers": [], "allocations": []}, f"{bk}/oauth/device": ov}

    def _h(req):
        m, path = req.method, req.url.path.removeprefix("/api/v1")
        jb = json.loads(req.content) if req.content else None
        seen.append((m, path, req.url.query.decode(), jb))
        if m == "GET" and path == f"{bp}/provider-owner":
            own.append(1)
            if len(own) == 1:
                return httpx.Response(
                    200, content=b"null", headers={"content-type": "application/json"}
                )
            return httpx.Response(200, json={"user_id": u})
        if m == "DELETE":
            d = {"deleted_pools": [{"id": lp, "project_id": p}]}
            if path == f"{bk}/team":
                return httpx.Response(200, json=vk)
            return httpx.Response(200, json=d) if path == bk else httpx.Response(204)
        if path in {"/projects", "/system/projects"}:
            return httpx.Response(200, json=[pr] if m == "GET" else pr)
        if m == "POST" and path in {f"{bp}/api-keys", f"{bp}/api-keys/{k}/rotate"}:
            return httpx.Response(200, json=iss)
        val, ls = (
            rt[path],
            {f"{bp}/members", f"{bp}/api-keys", f"{bv}/keys", f"{bv}/teams", f"{bk}/pools"},
        )
        return httpx.Response(200, json=[val] if m == "GET" and path in ls else val)

    st, env = FileCredentialStore(tmp_path / "cfg"), {"POLYWEB_ADMIN_TOKEN": _JWT}
    p_sw, tx = AdminMcpPolicy(allow_secret_writes=True), httpx.MockTransport(_h)
    cfg = AdminMcpConfig(_URL, policy=p_sw, credential_store=st, environ=env, transport=tx)
    s = create_admin_server(cfg)
    ub = {"rate": {"limit": 5, "window_seconds": 30}, "budget": {"limit": "25.00", "period": "day"}}
    cu, ck = {"capacity": {"limit": 20, "window_seconds": 30}}, e1 | {"secret": "sk-1"}
    rk = {"expected_generation": 1, "secret": "sk-2"}
    blk = {"changes": [{"user_id": u, "role": "admin"}]}
    ro_a = pj | {"operation": "search", "body": {"strategy": "free_first"}}
    cases = (
        ("list_projects", {"include_archived": False}, ("items", 0, "id"), p),
        ("list_system_projects", {}, ("items", 0, "id"), p),
        ("create_project", {"body": {"name": "A"}}, ("slug",), "a"),
        ("get_project_access", pj, ("project_id",), p),
        ("get_project_provider_owner", pj, (), {"provider_owner": None}),
        ("get_project_provider_owner", pj, ("provider_owner", "user_id"), u),
        ("archive_project", pj | cf, ("status",), "archived"),
        ("transfer_project_provider_owner", pj | cf | {"body": {"user_id": u}}, ("user_id",), u),
        ("list_project_members", pj, ("items", 0, "user_id"), u),
        ("add_project_member", pj | {"body": {"email": "a@x.co"}}, ("user_id",), u),
        ("update_project_member", pu | {"body": {"role": "admin"}}, ("user_id",), u),
        ("bulk_update_project_members", pj | {"body": blk}, ("items", 0, "user_id"), u),
        ("remove_project_member", pu | cf, (), {"removed": True, **pu}),
        ("list_project_api_keys", pj, ("items", 0, "id"), k),
        ("issue_project_api_key", pj | {"body": {"label": "ci"}}, ("key",), _RAW),
        ("rotate_project_api_key", pk | cf, ("key",), _RAW),
        ("revoke_project_api_key", pk | cf, (), {"revoked": True, **pk}),
        ("list_vault_keys", {}, ("items", 0, "id"), k),
        ("create_vault_key", {"body": ck}, ("id",), k),
        ("update_vault_key", ky | {"body": cu}, ("id",), k),
        ("update_vault_key", ky | {"body": {"capacity": None}}, ("id",), k),
        ("rotate_vault_key", ky | cf | {"body": rk}, ("generation",), 2),
        ("delete_vault_key", ky | cf, ("deleted_pools", 0, "id"), lp),
        ("start_vault_key_oauth", ky, ("user_code",), "A-1"),
        ("poll_vault_key_oauth", ky, ("status",), "pending"),
        ("get_vault_key_oauth_status", ky, ("status",), "disconnected"),
        ("disconnect_vault_key_oauth", ky | cf, (), {"disconnected": True, **ky}),
        ("list_vault_projects", {}, ("items", 0, "id"), p),
        ("list_vault_teams", {}, ("items", 0, "id"), lp),
        ("create_vault_team", {"body": {"label": "Team A"}}, ("id",), lp),
        ("assign_vault_key_team", ky | {"team_pool_id": lp}, ("team_pool_id",), lp),
        ("clear_vault_key_team", ky, ("team_pool_id",), None),
        ("list_key_pools", ky, ("items", 0, "id"), lp),
        ("create_key_pool", ky | {"body": {"label": "p1"}}, ("id",), lp),
        ("get_key_pool", pl, ("id",), lp),
        ("update_key_pool", pl | {"body": ub}, ("id",), lp),
        ("update_key_pool", pl | {"body": {"budget": None}}, ("id",), lp),
        ("delete_key_pool", pl | cf, (), {"deleted": True, **pl}),
        ("assign_key_pool", pl | pj, ("project_id",), p),
        ("unassign_key_pool", pl | cf, ("project_id",), None),
        ("copy_key_pool", pl | pj | {"label": "c"}, ("label",), "c"),
        ("list_project_pools", pj, ("items", 0, "pool_id"), lp),
        ("list_project_credentials", pj, ("items", 0, "id"), k),
        ("get_project_providers", pj, ("project_id",), p),
        ("list_project_bindings", pj, ("items", 0, "id"), b),
        ("get_project_routing_order", pj, ("revision",), 2),
        ("set_project_routing_order", ro_a, ("search", "strategy"), "free_first"),
    )
    dest_n = 0
    for name, args, path, want in cases:
        if "confirm" in args:
            dest_n, n0 = dest_n + 1, len(seen)
            ep = await _err(s, name, **(args | {"confirm": False}))
            assert ep["code"] == "confirmation_required" and len(seen) == n0
        got = await _call(s, name, **args)
        assert reduce(getitem, path, got) == want
        if name == "list_project_api_keys":
            assert "key" not in got["items"][0]
        if name in {"create_vault_key", "rotate_vault_key"}:
            assert "sk-1" not in json.dumps(got) and "sk-2" not in json.dumps(got)
        if name in {"issue_project_api_key", "rotate_project_api_key"}:
            assert "One-time" in got["warning"]
    wp = {"rate": {"limit": 5, "window_seconds": 30}, "budget": {"limit": 25.0, "period": "day"}}
    assert dest_n == 10 and ("GET", "/projects", "include_archived=false", None) in seen
    assert any(
        m == "POST" and pth == f"{bv}/keys" and jb["secret"] == "sk-1" for m, pth, _, jb in seen
    )
    assert ("POST", f"{bk}/rotate", "", rk) in seen
    assert ("PATCH", bk, "", cu) in seen and ("PATCH", bk, "", {"capacity": None}) in seen
    assert ("PATCH", bl, "", wp) in seen and ("PATCH", bl, "", {"budget": None}) in seen
    n_pre = len(seen)
    for name, args, tok in (
        ("update_vault_key", ky | {"body": {"capacity": {"limit": 10}}}, "capacity"),
        ("update_vault_key", ky | {"body": {"capacity": {"window_seconds": 30}}}, "capacity"),
        ("update_vault_key", ky | {"body": {"capacity": {}}}, "capacity"),
        ("update_key_pool", pl | {"body": {"rate": {"limit": 10}}}, "rate"),
        ("update_key_pool", pl | {"body": {"rate": {"window_seconds": 30}}}, "rate"),
        ("update_key_pool", pl | {"body": {"rate": {}}}, "rate"),
        ("update_key_pool", pl | {"body": {"rate": None}}, "rate"),
        ("update_key_pool", pl | {"body": {"label": None}}, "label"),
        ("update_key_pool", pl | {"body": {"budget": {"limit": "10.0"}}}, "budget"),
        ("get_key_pool", {"pool_id": "../bad"}, "pool_id"),
    ):
        ep = await _err(s, name, **args)
        assert ep["code"] == "validation_error" and tok in ep["detail"]
    assert len(seen) == n_pre
    await _check_prehandler_and_strict_confirm(s, pj, ky, pl, cf, seen)
