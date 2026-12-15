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
}


async def test_admin_mcp_cache_policy_and_schema_normalization() -> None:
    def _mk(**kw: object):
        pol = AdminMcpPolicy(toolsets=frozenset({AdminToolset.CACHE}), **kw)
        return create_admin_server(AdminMcpConfig(policy=pol))

    t_def = {t.name for t in await _mk().list_tools()}
    t_ro = {t.name for t in await _mk(read_only=True, allow_secret_writes=True).list_tools()}
    s_all = _mk(allow_secret_writes=True)
    tools = {t.name: t for t in await s_all.list_tools()}
    assert "set_system_cache_secret" not in t_def and len(t_def) == 4
    assert t_ro == {"get_system_cache_config", "classify_system_cache_query"}
    assert set(tools) == set(_CACHE_ANN)
    hs = ("readOnly", "destructive", "idempotent", "openWorld")
    for name, want_ann in _CACHE_ANN.items():
        t = tools[name]
        raw = json.dumps(t.inputSchema) + json.dumps(t.outputSchema or {})
        assert '"$ref"' not in raw and '"$defs"' not in raw and "ctx" not in t.inputSchema
        assert t.inputSchema.get("title") == f"{name}Arguments"
        assert t.description and t.description == inspect.cleandoc(t.description)
        assert t.annotations and tuple(getattr(t.annotations, f"{k}Hint") for k in hs) == want_ann
    for non_secret in ("update_system_cache_config", "test_system_cache_connection"):
        raw = json.dumps(tools[non_secret].inputSchema)
        assert "_api_key" not in raw or "clear_" in raw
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
