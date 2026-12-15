"""Unit tests for Admin MCP Providers, Routing, Limits, Settings, Observability, and System."""

import inspect
import json
from functools import reduce
from operator import getitem

import httpx

from polyweb.infrastructure.client_credentials import FileCredentialStore
from polyweb.mcp.admin_policy import AdminMcpPolicy, AdminToolset
from polyweb.mcp.admin_server import AdminMcpConfig, create_admin_server
from tests.unit.mcp.test_admin_mcp_projects_vault import _call, _err
from tests.unit.services import test_admin_client_system as fx

_URL, _PTOK = "http://127.0.0.1:8001", "pt-sec-999"
_JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyIn0.sig"
_SPEC_RAW = (
    "list_provider_prices:p:R list_providers:p:R get_provider:p:R update_provider:p:Wi "
    "test_provider:p:Wo reset_provider_circuit_breaker:p:D get_routing_config:g:R "
    "update_routing_config:g:Wi get_manual_quota:l:R set_manual_quota:l:Wi "
    "delete_manual_quota:l:D get_provider_limits:l:R update_provider_limit:l:Wi "
    "set_provider_usd_budget:l:Wi get_provider_limit_history:l:R sync_provider_limits:l:Wo "
    "list_provider_vault_key_usage:l:R sync_provider_vault_key_limits:l:Wo "
    "get_system_settings:e:R update_system_settings:e:Wi get_project_settings:e:R "
    "update_project_settings:e:Wi preview_project_settings_copy:e:R "
    "apply_project_settings_copy:e:D get_project_serper_intent_config:e:R "
    "update_project_serper_intent_config:e:Wi set_project_serper_intent_api_key:e:W "
    "test_project_serper_intent_connection:e:Wo list_project_traces:o:R get_project_trace:o:R "
    "get_project_usage:o:R get_project_dashboard:o:R get_system_stats:o:R "
    "get_system_dashboard:o:R run_project_retention:r:D get_system_version:s:R "
    "get_system_update_plan:s:Ro start_system_update:s:Do"
)
_SPEC = tuple(r.split(":") for r in _SPEC_RAW.split())
_ANN = {
    "R": "1010",
    "Ro": "1011",
    "W": "0000",
    "Wi": "0010",
    "Wo": "0001",
    "D": "0100",
    "Do": "0101",
}


def _mock_ops_transport(seen):
    ex, pj, k, tid = "/providers/exa", f"/projects/{fx._PS}", fx._KS, fx._TID
    use, cpy = fx._PJ | {"generated_at": fx._T}, fx._PLAN | {"bindings_copied": []}
    cpy["audit_event_id"] = fx._AS
    dsh = fx._ST | {"generated_at": fx._T, "provider_limits": [fx._LIM]}
    rt = {"/provider-prices": [fx._PR], "/providers": [fx._PSR], ex: fx._PSR, f"{ex}/test": fx._PTR}
    rt |= {f"{ex}/circuit-breaker/reset": fx._EX | fx._CB, "/routing/config": fx._RC}
    rt |= {f"{ex}/manual-quota": fx._MQR, f"{ex}/limits": fx._LIM, f"{ex}/budgets/keyed": fx._LIM}
    rt |= {f"{ex}/limits/keyed/search": fx._LIM, f"{ex}/limits/history": fx._HIS}
    rt |= {f"{ex}/limits/sync": fx._SYN, f"{ex}/limits/keys": [fx._VK], "/system/settings": fx._SYS}
    rt |= {f"{ex}/limits/keys/{k}/sync": fx._SYN, f"{pj}/settings": fx._RES}
    rt |= {f"{pj}/traces": fx._TRL, f"{pj}/settings/copy/preview": fx._PLAN}
    rt |= {f"{pj}/settings/copy": cpy, f"{pj}/traces/{tid}": fx._TS | {"input": "q", "spans": []}}
    rt |= {f"{pj}/usage": use, f"{pj}/dashboard": use, "/stats": fx._ST, "/dashboard": dsh}
    rt |= {f"{pj}/retention/runs": fx._RET, "/system/version": fx._BLD}
    rt["/system/updates/plan"] = fx._UP
    si_cfg = {
        "project_id": fx._PS,
        "revision": 2,
        "system_revision": 1,
        "enabled": True,
        "base_url": "http://localhost:8080",
        "effective_base_url": "http://localhost:8080",
        "model": "typesafe/jev-1.14",
        "min_confidence": 0.75,
        "timeout_ms": 900,
        "api_key_configured": True,
        "system_api_key_configured": False,
    }
    si_tst = {
        "ok": True,
        "latency_ms": 12.0,
        "detail": "Classifier ready",
        "selected_search_type": "scholar",
        "confidence": 0.94,
        "model": "typesafe/jev-1.14",
        "tested_at": fx._T,
    }
    rt |= {f"{pj}/serper-intent/config": si_cfg, f"{pj}/serper-intent/test-connection": si_tst}
    mq_n, up_n, ct = [], [], {"content-type": "application/json"}

    def _h(req):
        m, path, qs = req.method, req.url.path.removeprefix("/api/v1"), req.url.query.decode()
        seen.append((f"{m} {path}" + (f"?{qs}" if qs else ""), json.loads(req.content or "null")))
        if m == "GET" and path == f"{ex}/manual-quota" and (mq_n.append(1) or len(mq_n) == 1):
            return httpx.Response(200, content=b"null", headers=ct)
        if m == "DELETE" and path == f"{ex}/manual-quota":
            return httpx.Response(204)
        if m == "POST" and path == "/system/updates":
            tok = _PTOK if (up_n.append(1) or len(up_n) == 1) else None
            return httpx.Response(202, json=fx._US | {"progress_token": tok})
        return httpx.Response(200, json=rt[path])

    return httpx.MockTransport(_h)


async def test_all_77_registration_policy_schemas_and_annotations():
    def _mk(**kw):
        return create_admin_server(AdminMcpConfig(policy=AdminMcpPolicy(**kw)))

    s_all = _mk(allow_secret_writes=True)
    tools = {t.name: t for t in await s_all.list_tools()}
    mgr = {t.name: t for t in s_all._tool_manager.list_tools()}
    assert len(_SPEC) == 38 and len(tools) == 81 and len(await _mk().list_tools()) == 76
    assert "set_project_serper_intent_api_key" in tools
    assert "set_project_serper_intent_api_key" not in {t.name for t in await _mk().list_tools()}
    assert {n for n, _, _ in _SPEC} <= set(tools)
    for n, t in tools.items():
        s_in, s_out, d = t.inputSchema, t.outputSchema or {}, t.description
        raw = json.dumps(s_in) + json.dumps(s_out)
        assert '"$ref"' not in raw and '"$defs"' not in raw and mgr[n].context_kwarg == "ctx"
        assert not mgr[n].fn_metadata.wrap_output and s_in.get("title") == f"{n}Arguments"
        assert s_out.get("title") == f"{n}Output" and d and d == inspect.cleandoc(d)
        assert "ctx" not in s_in.get("properties", {})
    hs = ("readOnly", "destructive", "idempotent", "openWorld")
    for n, _, c in _SPEC:
        a = tools[n].annotations
        assert a and tuple(getattr(a, f"{k}Hint") for k in hs) == tuple(x == "1" for x in _ANN[c])
    assert tools["set_provider_usd_budget"].annotations.title == "Set Provider USD Budget"
    ts, sw = AdminToolset, {"allow_secret_writes": True}
    ps_t, er_t = frozenset({ts.PROVIDERS, ts.SYSTEM}), frozenset({ts.SETTINGS, ts.OBSERVABILITY})
    p_list = (sw | {"read_only": True}, sw | {"allow_destructive": False})
    p_list = (*p_list, {"toolsets": ps_t}, {"toolsets": er_t | {ts.RETENTION}})
    ro, nd, ps, er = [{t.name for t in await _mk(**kw).list_tools()} for kw in p_list]
    ro_o, d_o = {n for n, _, c in _SPEC if c[0] == "R"}, {n for n, _, c in _SPEC if c[0] == "D"}
    assert len(ro) == 39 and "preview_project_settings_copy" in ro and ro_o <= ro
    assert not (({n for n, _, _ in _SPEC} - ro_o) & ro) and len(nd) == 66 and not (d_o & nd)
    assert ps == {"get_system_health"} | {n for n, g, _ in _SPEC if g in "ps"}
    er_no_sw = {n for n, g, _ in _SPEC if g in "eor" and n != "set_project_serper_intent_api_key"}
    assert er == er_no_sw


async def _check_prehandler_and_strict_confirm(s, pa, cases, seen, n_pre):
    sec = "bad-dec-sec"
    for body in ({"exa_monthly_budget_usd": sec}, {"parallel_free_seed_usd": {}}):
        ep = await _err(s, "update_provider", secret=sec, **(pa | {"body": body}))
        assert ep["code"] == "validation_error" and ep["detail"] == "invalid input parameters"
    for bad_c in (1, "yes", "true", "on"):
        for name, base in ((n, a) for n, a, *_ in cases if "confirm" in a):
            ep = await _err(s, name, **(base | {"confirm": bad_c}))
            assert ep["code"] == "validation_error" and ep["detail"] == "invalid input parameters"
    assert len(seen) == n_pre


async def test_all_34_ops_tools_guards_and_token_stripping(tmp_path):
    p, p2, k, lp, a, tid, seen = fx._PS, fx._P2S, fx._KS, fx._LS, fx._AS, fx._TID, []
    st, env = FileCredentialStore(tmp_path / "cfg"), {"POLYWEB_ADMIN_TOKEN": _JWT}
    tx = _mock_ops_transport(seen)
    s = create_admin_server(AdminMcpConfig(_URL, credential_store=st, environ=env, transport=tx))
    ex, pj, cf = "/providers/exa", f"/projects/{p}", {"confirm": True}
    pa, ja, ka = {"provider_id": "exa"}, {"project_id": p}, {"auth_mode": "keyed"}
    lr = {"provider": "exa", "auth_mode": "keyed", "operation": "search", "version": 1}
    cp = {"source_project_id": p2, "expected_source_revision": 1, "expected_target_revision": 0}
    cp["expected_system_revision"] = 1
    a_up, a_rc = pa | {"body": {"enabled": False}}, {"body": {"max_attempts": 5}}
    a_mq1, a_mq2 = pa | {"credential_id": k}, pa | {"body": fx._MQB, "pool_id": lp}
    a_dmq, a_lim = pa | cf | {"pool_id": lp}, pa | ka | {"operation": "search", "body": lr}
    a_bud, a_sk = pa | ka | {"body": {"version": 1, "search_usd": "10"}}, pa | {"key_id": k}
    a_his = pa | ka | {"limit": 10, "cursor": "c0"}
    a_su = {"body": {"expected_revision": 1, "routing": {"max_attempts": 5}}}
    a_pu = ja | {"body": {"expected_revision": 0, "routing": {"max_attempts": 4}}}
    a_cp, a_ap = ja | {"body": cp}, ja | cf | {"body": cp}
    a_tr = ja | {"limit": 10, "operation": "search", "outcome": "error", "cursor": "c1"}
    a_rt, a_pl = ja | cf | {"body": {"data_class": "traces"}}, {"channel": "beta"}
    a_pl["target_version"], a_st = "v1.2.3", cf | {"body": {"target_version": "1.2.3"}}
    hq = f"{ex}/limits/history?limit=10&auth_mode=keyed&cursor=c0"
    tq = f"{pj}/traces?limit=10&operation=search&outcome=error&cursor=c1"
    uq, dm = "/system/updates/plan?channel=beta&target_version=v1.2.3", {"deleted": True, **pa}
    q_cb, q_mqk = f"POST {ex}/circuit-breaker/reset", f"GET {ex}/manual-quota?credential_id={k}"
    q_sk, q_pv = f"POST {ex}/limits/keys/{k}/sync", f"POST {pj}/settings/copy/preview"
    p_d, nc = ("provider_limits", 0, "provider"), fx._HIS["next_cursor"]
    cases = (
        ("list_provider_prices", {}, "GET /provider-prices", ("items", 0, "provider_id"), "exa"),
        ("list_providers", {}, "GET /providers", ("items", 0, "provider_id"), "exa"),
        ("get_provider", pa, f"GET {ex}", ("provider_id",), "exa"),
        ("update_provider", a_up, f"PATCH {ex}", ("provider_id",), "exa"),
        ("test_provider", pa, f"POST {ex}/test", ("ok",), True),
        ("reset_provider_circuit_breaker", pa | cf, q_cb, ("state",), "closed"),
        ("get_routing_config", {}, "GET /routing/config", ("max_attempts",), 3),
        ("update_routing_config", a_rc, "PUT /routing/config", ("max_attempts",), 3),
        ("get_manual_quota", pa, f"GET {ex}/manual-quota", (), {"manual_quota": None}),
        ("get_manual_quota", a_mq1, q_mqk, ("manual_quota", "provider"), "exa"),
        ("set_manual_quota", a_mq2, f"PUT {ex}/manual-quota?pool_id={lp}", ("provider",), "exa"),
        ("delete_manual_quota", a_dmq, f"DELETE {ex}/manual-quota?pool_id={lp}", (), dm),
        ("get_provider_limits", pa, f"GET {ex}/limits", ("provider",), "exa"),
        ("update_provider_limit", a_lim, f"PATCH {ex}/limits/keyed/search", ("provider",), "exa"),
        ("set_provider_usd_budget", a_bud, f"PUT {ex}/budgets/keyed", ("provider",), "exa"),
        ("get_provider_limit_history", a_his, f"GET {hq}", ("next_cursor",), nc),
        ("sync_provider_limits", pa, f"POST {ex}/limits/sync", ("status",), "synced"),
        ("list_provider_vault_key_usage", pa, f"GET {ex}/limits/keys", ("items", 0, "key_id"), k),
        ("sync_provider_vault_key_limits", a_sk, q_sk, ("status",), "synced"),
        ("get_system_settings", {}, "GET /system/settings", ("revision",), 1),
        ("update_system_settings", a_su, "PUT /system/settings", ("revision",), 1),
        ("get_project_settings", ja, f"GET {pj}/settings", ("namespace",), "projects"),
        ("update_project_settings", a_pu, f"PUT {pj}/settings", ("system_revision",), 1),
        ("preview_project_settings_copy", a_cp, q_pv, ("source_project_id",), p2),
        ("apply_project_settings_copy", a_ap, f"POST {pj}/settings/copy", ("audit_event_id",), a),
        (
            "get_project_serper_intent_config",
            ja,
            f"GET {pj}/serper-intent/config",
            ("api_key_configured",),
            True,
        ),
        (
            "update_project_serper_intent_config",
            ja
            | {
                "body": {
                    "expected_revision": 1,
                    "enabled": True,
                    "base_url": "http://localhost:8080",
                }
            },
            f"PUT {pj}/serper-intent/config",
            ("revision",),
            2,
        ),
        (
            "test_project_serper_intent_connection",
            ja | {"base_url": "http://localhost:8080", "query": "arxiv"},
            f"POST {pj}/serper-intent/test-connection",
            ("selected_search_type",),
            "scholar",
        ),
        ("list_project_traces", a_tr, f"GET {tq}", ("items", 0, "trace_id"), tid),
        ("get_project_trace", ja | {"trace_id": tid}, f"GET {pj}/traces/{tid}", ("trace_id",), tid),
        ("get_project_usage", ja | {"limit": 7}, f"GET {pj}/usage?limit=7", ("project_id",), p),
        ("get_project_dashboard", ja, f"GET {pj}/dashboard?limit=20", ("project_id",), p),
        ("get_system_stats", {"limit": 5}, "GET /stats?limit=5", ("notice",), "ok"),
        ("get_system_dashboard", {}, "GET /dashboard?limit=20", p_d, "exa"),
        ("run_project_retention", a_rt, f"POST {pj}/retention/runs", ("status",), "completed"),
        ("get_system_version", {}, "GET /system/version", ("version",), "1.0.0"),
        ("get_system_update_plan", a_pl, f"GET {uq}", ("channel",), "stable"),
        ("start_system_update", a_st, "POST /system/updates", ("has_progress_token",), True),
    )
    dest_n = 0
    for name, args, req_w, path, want in cases:
        if "confirm" in args:
            dest_n, n0 = dest_n + 1, len(seen)
            ep = await _err(s, name, **(args | {"confirm": False}))
            assert ep["code"] == "confirmation_required" and len(seen) == n0
        got = await _call(s, name, **args)
        assert reduce(getitem, path, got) == want and seen[-1][0] == req_w
        if name == "start_system_update":
            assert _PTOK not in json.dumps(got) and "progress_token" not in got
    u2 = await _call(s, "start_system_update", **a_st)
    assert "progress_token" not in u2 and u2["has_progress_token"] is False and dest_n == 5
    assert len({c[0] for c in cases}) == 37 and (f"PATCH {ex}", {"enabled": False}) in seen
    # Verify SECRET_WRITE-gated set_project_serper_intent_api_key works and never echoes secrets.
    s_sw = create_admin_server(
        AdminMcpConfig(
            _URL,
            policy=AdminMcpPolicy(allow_secret_writes=True),
            credential_store=st,
            environ=env,
            transport=tx,
        )
    )
    sec_tok = "sk-mcp-intent-secret-999"
    sw_res = await _call(
        s_sw,
        "set_project_serper_intent_api_key",
        project_id=p,
        body={"expected_revision": 2, "api_key": sec_tok},
    )
    assert sw_res["api_key_configured"] is True and sec_tok not in json.dumps(sw_res)
    assert seen[-1] == (
        f"PUT {pj}/serper-intent/config",
        {"expected_revision": 2, "api_key": sec_tok},
    )
    n_pre, bad_lr = len(seen), a_lim | {"body": lr | {"provider": "brave"}}
    for name, args, tok in (
        ("update_provider", pa | {"body": {"priority": 10}}, "priority"),
        ("get_manual_quota", pa | {"credential_id": k, "pool_id": lp}, "credential_id"),
        ("get_provider", {"provider_id": "../bad"}, "provider_id"),
        ("update_provider_limit", bad_lr, "match"),
        ("get_project_trace", ja | {"trace_id": "bad"}, "trace_id"),
        ("start_system_update", cf | {"body": {"target_version": "bad"}}, "semantic version"),
    ):
        ep = await _err(s, name, **args)
        assert ep["code"] == "validation_error" and tok in ep["detail"]
    smuggle = "sk-mcp-probe-smuggle-999"
    ep_sm = await _err(
        s, "test_project_serper_intent_connection", secret=smuggle, **(ja | {"api_key": smuggle})
    )
    assert ep_sm["code"] == "validation_error" and ep_sm["detail"] == "invalid input parameters"
    assert len(seen) == n_pre
    await _check_prehandler_and_strict_confirm(s, pa, cases, seen, n_pre)
