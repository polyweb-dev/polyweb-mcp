"""Unit tests for Admin MCP system cache toolset, schemas, policy, and secret hygiene."""

from __future__ import annotations

import inspect
import json
from pathlib import Path

import httpx

from polyweb.infrastructure.client_credentials import FileCredentialStore
from polyweb.mcp.admin_policy import AdminMcpPolicy, AdminToolset
from polyweb.mcp.admin_server import AdminMcpConfig, create_admin_server
from tests.unit.mcp.test_admin_mcp_projects_vault import _call, _err

_URL = "http://127.0.0.1:8001"
_JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyIn0.sig"
_T = "2026-12-12T12:00:00Z"
_CFG = {
    "revision": 4,
    "config": {"classifier_backend": "systemone_http", "classifier_base_url": "http://127.0.0.1:9"},
    "secrets": {
        "qdrant_configured": False,
        "embedding_configured": False,
        "rerank_configured": False,
        "classifier_configured": True,
    },
}
_PROBE = {"target": "classifier", "ok": True, "latency_ms": 5.0, "detail": "ready", "tested_at": _T}
_CLF = {
    "category": "evergreen",
    "sub_category": "encyclopedic",
    "recommended_ttl_seconds": 86400,
    "confidence": 0.95,
    "source": "systemone_http",
    "reason": "classified",
    "cacheable": True,
    "inference_ms": 9.0,
    "cacheable_score": 0.9,
    "model": "typesafe/jev-1.14",
}
_CACHE_ANN = {
    "get_system_cache_config": (True, False, True, False),
    "update_system_cache_config": (False, False, True, False),
    "set_system_cache_secret": (False, False, False, False),
    "test_system_cache_connection": (False, False, False, True),
    "classify_system_cache_query": (True, False, True, True),
    "get_project_cache_models": (True, False, True, False),
    "update_project_cache_models": (False, False, True, False),
    "set_project_cache_model_secret": (False, False, False, False),
    "test_project_cache_model_connection": (False, False, False, True),
    "get_cache_metrics": (True, False, True, False),
    "list_project_cache_entries": (True, False, True, False),
    "purge_cache": (False, True, False, False),
}


async def test_admin_mcp_cache_policy_and_schema_normalization() -> None:
    def _mk(**kw: object):
        pol = AdminMcpPolicy(toolsets=frozenset({AdminToolset.CACHE}), **kw)
        return create_admin_server(AdminMcpConfig(policy=pol))

    t_def = {t.name for t in await _mk().list_tools()}
    t_ro = {t.name for t in await _mk(read_only=True, allow_secret_writes=True).list_tools()}
    t_nd = {
        t.name for t in await _mk(allow_destructive=False, allow_secret_writes=True).list_tools()
    }
    s_all = _mk(allow_secret_writes=True)
    tools = {t.name: t for t in await s_all.list_tools()}
    assert "set_system_cache_secret" not in t_def and "set_project_cache_model_secret" not in t_def
    assert len(t_def) == 10 and "purge_cache" not in t_nd and "purge_cache" not in t_ro
    assert t_ro == {
        "get_system_cache_config",
        "classify_system_cache_query",
        "get_project_cache_models",
        "get_cache_metrics",
        "list_project_cache_entries",
    }
    assert set(tools) == set(_CACHE_ANN)
    hs = ("readOnly", "destructive", "idempotent", "openWorld")
    for name, want_ann in _CACHE_ANN.items():
        t = tools[name]
        raw = json.dumps(t.inputSchema) + json.dumps(t.outputSchema or {})
        assert '"$ref"' not in raw and '"$defs"' not in raw and "ctx" not in t.inputSchema
        assert t.inputSchema.get("title") == f"{name}Arguments"
        assert t.description and t.description == inspect.cleandoc(t.description)
        assert t.annotations and tuple(getattr(t.annotations, f"{k}Hint") for k in hs) == want_ann
    for non_secret in (
        "update_system_cache_config",
        "test_system_cache_connection",
        "update_project_cache_models",
        "test_project_cache_model_connection",
    ):
        raw = json.dumps(tools[non_secret].inputSchema)
        for slot in ("qdrant", "embedding", "rerank", "classifier"):
            assert f'"{slot}_api_key"' not in raw


async def test_admin_mcp_cache_tools_execution_and_secret_redaction(tmp_path: Path) -> None:
    seen: list[tuple[str, str, object]] = []
    echo_err: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content) if req.content else None
        seen.append((req.method, req.url.path, body))
        if echo_err:
            return httpx.Response(422, json={"detail": f"failed for {echo_err[0]}"})
        if req.url.path.endswith("/config"):
            return httpx.Response(200, json=_CFG)
        if req.url.path.endswith("/test-connection"):
            return httpx.Response(200, json=_PROBE)
        return httpx.Response(200, json=_CLF)

    st = FileCredentialStore(tmp_path / "cfg")
    pol = AdminMcpPolicy(toolsets=frozenset({AdminToolset.CACHE}), allow_secret_writes=True)
    cfg = AdminMcpConfig(
        _URL,
        credential_store=st,
        environ={"POLYWEB_ADMIN_TOKEN": _JWT},
        transport=httpx.MockTransport(handler),
        policy=pol,
    )
    srv = create_admin_server(cfg)

    got_cfg = await _call(srv, "get_system_cache_config")
    assert got_cfg["revision"] == 4 and got_cfg["secrets"]["classifier_configured"] is True

    upd = {"expected_revision": 4, "config": {}, "clear_qdrant_api_key": True}
    await _call(srv, "update_system_cache_config", body=upd)
    assert seen[-1][:2] == ("PUT", "/api/v1/system/cache/config")
    assert isinstance(seen[-1][2], dict) and seen[-1][2]["clear_qdrant_api_key"] is True

    ep1 = await _err(
        srv,
        "update_system_cache_config",
        secret="sk-nope-1",
        body=upd | {"classifier_api_key": "sk-nope-1"},
    )
    ep2 = await _err(
        srv,
        "test_system_cache_connection",
        secret="sk-nope-2",
        body={"target": "classifier", "classifier_api_key": "sk-nope-2"},
    )
    assert ep1["code"] == "validation_error" and ep2["code"] == "validation_error"

    res_p = await _call(
        srv,
        "test_system_cache_connection",
        body={"target": "classifier", "classifier_base_url": "http://127.0.0.1:9"},
    )
    assert res_p["ok"] is True and seen[-1][0] == "POST"

    res_c = await _call(srv, "classify_system_cache_query", body={"query": "what is tcp"})
    assert res_c["category"] == "evergreen" and seen[-1][1].endswith("/systemone/classify")

    res_s = await _call(
        srv,
        "set_system_cache_secret",
        expected_revision=4,
        slot="classifier",
        api_key="sk-secret-mcp-1",
    )
    assert "sk-secret-mcp-1" not in json.dumps(res_s)
    assert seen[-2][:2] == ("GET", "/api/v1/system/cache/config")
    assert seen[-1][:2] == ("PUT", "/api/v1/system/cache/config")
    assert isinstance(seen[-1][2], dict) and seen[-1][2]["classifier_api_key"] == "sk-secret-mcp-1"

    n_before = len(seen)
    ep_cf = await _err(
        srv,
        "set_system_cache_secret",
        secret="sk-secret-mcp-2",
        expected_revision=99,
        slot="classifier",
        api_key="sk-secret-mcp-2",
    )
    assert ep_cf["code"] == "conflict" and len(seen) == n_before + 1

    ep_bl = await _err(
        srv, "set_system_cache_secret", expected_revision=4, slot="classifier", api_key="   "
    )
    assert ep_bl["code"] == "validation_error"

    echo_err.append("sk-secret-mcp-3")
    ep_ec = await _err(
        srv,
        "set_system_cache_secret",
        secret="sk-secret-mcp-3",
        expected_revision=4,
        slot="classifier",
        api_key="sk-secret-mcp-3",
        config={},
    )
    assert ep_ec["code"] == "validation_error" and "[REDACTED]" in ep_ec["detail"]


async def test_admin_mcp_project_cache_models_and_top_level_smuggling(tmp_path: Path) -> None:
    pid = "11111111-1111-4111-8111-111111111111"
    pm_resp = {
        "project_id": pid,
        "revision": 3,
        "config": {"rerank_backend": "openai_compat", "rerank_base_url": "https://rr.example/v1"},
        "system_defaults": {"rerank_backend": "none", "classifier_backend": "heuristic"},
        "secrets": {"rerank_configured": True, "classifier_configured": False},
    }
    seen: list[tuple[str, str, object]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.method, req.url.path, json.loads(req.content) if req.content else None))
        if req.url.path.endswith("/test-connection"):
            return httpx.Response(200, json=_PROBE | {"target": "rerank"})
        if req.url.path.endswith("/metrics"):
            return httpx.Response(
                200, json={"total_lookups": 3, "total_hits": 2, "generated_at": _T}
            )
        if req.url.path.endswith("/entries"):
            return httpx.Response(200, json={"items": [], "total": 0})
        if req.method == "DELETE":
            return httpx.Response(200, json={"purged_removed": 2, "ran_at": _T})
        return httpx.Response(200, json=pm_resp)

    st = FileCredentialStore(tmp_path / "cfg")
    pol = AdminMcpPolicy(toolsets=frozenset({AdminToolset.CACHE}), allow_secret_writes=True)
    srv = create_admin_server(
        AdminMcpConfig(
            _URL,
            credential_store=st,
            environ={"POLYWEB_ADMIN_TOKEN": _JWT},
            transport=httpx.MockTransport(handler),
            policy=pol,
        )
    )
    got = await _call(srv, "get_project_cache_models", project_id=pid)
    assert got["revision"] == 3 and got["secrets"]["rerank_configured"] is True

    # Top-level secret smuggling & body secret/embedding smuggling rejected before HTTP call!
    n0 = len(seen)
    for name, kwargs, sec in (
        (
            "update_project_cache_models",
            {
                "project_id": pid,
                "body": {"expected_revision": 3, "config": {}},
                "rerank_api_key": "sk-top-smuggle",
            },
            "sk-top-smuggle",
        ),
        (
            "update_project_cache_models",
            {
                "project_id": pid,
                "body": {"expected_revision": 3, "config": {"embedding_backend": "tei"}},
            },
            "sk-top-smuggle",
        ),
        (
            "test_project_cache_model_connection",
            {
                "project_id": pid,
                "body": {"target": "rerank", "rerank_api_key": "sk-body-smuggle"},
            },
            "sk-body-smuggle",
        ),
    ):
        ep = await _err(srv, name, secret=sec, **kwargs)
        assert ep["code"] == "validation_error" and sec not in json.dumps(ep)
    assert len(seen) == n0

    await _call(
        srv,
        "update_project_cache_models",
        project_id=pid,
        body={"expected_revision": 3, "config": {}, "clear_rerank_api_key": True},
    )
    assert seen[-1][:2] == ("PUT", f"/api/v1/projects/{pid}/cache/models")

    await _call(
        srv,
        "test_project_cache_model_connection",
        project_id=pid,
        body={"target": "rerank", "rerank_base_url": "https://rr.example/v1"},
    )
    assert seen[-1][:2] == ("POST", f"/api/v1/projects/{pid}/cache/models/test-connection")

    res_sec = await _call(
        srv,
        "set_project_cache_model_secret",
        project_id=pid,
        expected_revision=3,
        slot="rerank",
        api_key="sk-proj-mcp-secret",
    )
    assert "sk-proj-mcp-secret" not in json.dumps(res_sec)
    assert seen[-1][:2] == ("PUT", f"/api/v1/projects/{pid}/cache/models")
    assert isinstance(seen[-1][2], dict) and seen[-1][2]["rerank_api_key"] == "sk-proj-mcp-secret"

    assert (await _call(srv, "get_cache_metrics"))["total_hits"] == 2
    assert seen[-1][:2] == ("GET", "/api/v1/system/cache/metrics")
    assert (await _call(srv, "get_cache_metrics", project_id=pid))["total_lookups"] == 3
    assert seen[-1][:2] == ("GET", f"/api/v1/projects/{pid}/cache/metrics")
    assert (await _call(srv, "list_project_cache_entries", project_id=pid, filters={"limit": 10}))[
        "total"
    ] == 0
    assert seen[-1][:2] == ("GET", f"/api/v1/projects/{pid}/cache/entries")
    assert (await _err(srv, "purge_cache", confirm=False))["code"] == "confirmation_required"
    assert (await _call(srv, "purge_cache", confirm=True))["purged_removed"] == 2
    assert seen[-1][:2] == ("DELETE", "/api/v1/account/cache")
    assert (
        await _call(
            srv, "purge_cache", project_id=pid, filters={"expired_only": True}, confirm=True
        )
    )["purged_removed"] == 2
    assert seen[-1][:2] == ("DELETE", f"/api/v1/projects/{pid}/cache")
