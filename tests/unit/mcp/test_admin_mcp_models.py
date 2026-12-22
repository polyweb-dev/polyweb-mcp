"""Unit tests for Admin MCP Model & Intelligence Registry toolset and secret hygiene."""

from __future__ import annotations

import inspect
import json
from pathlib import Path

import httpx

from polyweb.infrastructure.client_credentials import FileCredentialStore
from polyweb.mcp.admin_policy import AdminMcpPolicy, AdminToolMode, AdminToolset
from polyweb.mcp.admin_server import AdminMcpConfig, create_admin_server
from tests.unit.mcp.test_admin_mcp_projects_vault import _call, _err

_URL = "http://127.0.0.1:8001"
_JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyIn0.sig"
_T = "2026-12-18T12:00:00Z"
_PID = "11111111-1111-4111-8111-111111111111"
_SYS_CFG = {
    "revision": 3,
    "vault_revision": 1,
    "embedding": {
        "enabled": True,
        "deployment_mode": "cloud",
        "provider_preset": "openrouter",
        "backend": "openai_compat",
        "base_url": "https://openrouter.ai/api/v1",
        "model": "openai/text-embedding-3-small",
        "dimensions": 1536,
        "timeout_ms": 5000,
        "api_key_configured": True,
        "api_key_hint": "****1234",
    },
    "rerank": {"enabled": False, "backend": "none"},
    "decisions": {"enabled": True, "deployment_mode": "local", "backend": "heuristic"},
    "llm": None,
    "allow_private_endpoints": True,
    "presets": [],
}
_PRJ_CFG = {
    "project_id": _PID,
    "revision": 2,
    "vault_revision": 1,
    "embedding": None,
    "rerank": {
        "enabled": True,
        "deployment_mode": "cloud",
        "provider_preset": "cohere",
        "backend": "cohere_v2",
        "base_url": "https://api.cohere.com",
        "model": "rerank-v3.5",
        "api_key_configured": True,
        "api_key_hint": "****9999",
    },
    "decisions": None,
    "llm": None,
}
_DISC_RESP = {
    "ok": True,
    "models": [
        {
            "id": "openai/text-embedding-3-small",
            "name": "Text Embedding 3 Small",
            "provider": "openrouter",
            "capabilities": ["embedding"],
            "raw_id": "openai/text-embedding-3-small",
        }
    ],
    "provider_preset": "openrouter",
    "capability": "embedding",
    "endpoint_url": "https://openrouter.ai/api/v1/embeddings/models",
    "cached": False,
    "fetched_at": _T,
    "manual_entry_allowed": True,
}
_PROBE_RESP = {
    "ok": True,
    "capability": "embedding",
    "latency_ms": 9.2,
    "dimensions": 1536,
    "details": "Embedding probe succeeded",
    "tested_at": _T,
}
_MODELS_ANN = {
    "get_system_models_config": (True, False, True, False),
    "update_system_models_config": (False, False, True, False),
    "set_system_model_secret": (False, False, False, False),
    "discover_models": (False, False, False, True),
    "test_model_connection": (False, False, False, True),
    "get_project_models_config": (True, False, True, False),
    "update_project_models_config": (False, False, True, False),
    "set_project_model_secret": (False, False, False, False),
}


async def test_admin_mcp_models_policy_and_schema_normalization() -> None:
    def _mk(**kw: object):
        pol = AdminMcpPolicy(toolsets=frozenset({AdminToolset.MODELS}), **kw)
        return create_admin_server(AdminMcpConfig(policy=pol, tool_mode=AdminToolMode.DIRECT))

    t_def = {t.name for t in await _mk().list_tools()}
    t_ro = {t.name for t in await _mk(read_only=True, allow_secret_writes=True).list_tools()}
    s_all = _mk(allow_secret_writes=True)
    tools = {t.name: t for t in await s_all.list_tools()}
    assert "set_system_model_secret" not in t_def and "set_project_model_secret" not in t_def
    assert len(t_def) == 6
    assert t_ro == {"get_system_models_config", "get_project_models_config"}
    assert set(tools) == set(_MODELS_ANN)

    hs = ("readOnly", "destructive", "idempotent", "openWorld")
    for name, want_ann in _MODELS_ANN.items():
        t = tools[name]
        raw = json.dumps(t.inputSchema)
        assert '"$ref"' not in raw and '"$defs"' not in raw and "ctx" not in t.inputSchema
        assert t.outputSchema is None and '"title"' not in raw and '"default": null' not in raw
        assert t.description and t.description == inspect.cleandoc(t.description)
        assert t.annotations and tuple(getattr(t.annotations, f"{k}Hint") for k in hs) == want_ann

    for non_secret in (
        "update_system_models_config",
        "discover_models",
        "test_model_connection",
        "update_project_models_config",
    ):
        assert '"api_key"' not in json.dumps(tools[non_secret].inputSchema)


async def test_admin_mcp_models_execution_and_secret_redaction(tmp_path: Path) -> None:
    seen: list[tuple[str, str, object]] = []
    echo_err: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content) if req.content else None
        seen.append((req.method, req.url.path, body))
        if echo_err:
            return httpx.Response(422, json={"detail": f"failed for {echo_err[0]}"})
        if req.url.path.endswith("/discover"):
            return httpx.Response(200, json=_DISC_RESP)
        if req.url.path.endswith("/test-connection"):
            return httpx.Response(200, json=_PROBE_RESP)
        if "/projects/" in req.url.path:
            return httpx.Response(200, json=_PRJ_CFG)
        return httpx.Response(200, json=_SYS_CFG)

    st = FileCredentialStore(tmp_path / "cfg")
    pol = AdminMcpPolicy(toolsets=frozenset({AdminToolset.MODELS}), allow_secret_writes=True)
    srv = create_admin_server(
        AdminMcpConfig(
            _URL,
            credential_store=st,
            environ={"POLYWEB_ADMIN_TOKEN": _JWT},
            transport=httpx.MockTransport(handler),
            policy=pol,
            tool_mode=AdminToolMode.DIRECT,
        )
    )

    got = await _call(srv, "get_system_models_config")
    assert got["revision"] == 3 and got["embedding"]["api_key_configured"] is True

    await _call(
        srv,
        "update_system_models_config",
        body={"expected_revision": 3, "allow_private_endpoints": False},
    )
    assert seen[-1] == (
        "PUT",
        "/api/v1/system/models/config",
        {"expected_revision": 3, "allow_private_endpoints": False},
    )

    # Secret smuggling into non-secret tools is rejected before HTTP call
    n0 = len(seen)
    for tool_name, kwargs, sec in (
        (
            "discover_models",
            {
                "body": {
                    "capability": "embedding",
                    "provider_preset": "openrouter",
                    "api_key": "sk-no-1",
                }
            },
            "sk-no-1",
        ),
        (
            "test_model_connection",
            {"body": {"capability": "embedding", "api_key": "sk-no-2"}},
            "sk-no-2",
        ),
        (
            "update_system_models_config",
            {
                "body": {
                    "expected_revision": 3,
                    "embedding": {"enabled": True, "api_key": "sk-no-3"},
                }
            },
            "sk-no-3",
        ),
    ):
        ep = await _err(srv, tool_name, secret=sec, **kwargs)
        assert ep["code"] == "validation_error" and sec not in json.dumps(ep)
    assert len(seen) == n0

    disc_out = await _call(
        srv,
        "discover_models",
        body={"capability": "embedding", "provider_preset": "openrouter", "refresh": True},
    )
    assert disc_out["ok"] is True and seen[-1][:2] == ("POST", "/api/v1/system/models/discover")

    probe_out = await _call(srv, "test_model_connection", body={"capability": "embedding"})
    assert probe_out["dimensions"] == 1536
    assert seen[-1][:2] == ("POST", "/api/v1/system/models/test-connection")

    sec_out = await _call(
        srv,
        "set_system_model_secret",
        expected_revision=3,
        slot="embedding",
        api_key="sk-sys-mcp-secret-1",
    )
    assert "sk-sys-mcp-secret-1" not in json.dumps(sec_out)
    assert seen[-2][:2] == ("GET", "/api/v1/system/models/config")
    assert seen[-1][:2] == ("PUT", "/api/v1/system/models/config")
    assert isinstance(seen[-1][2], dict)
    assert seen[-1][2]["embedding"]["api_key"] == "sk-sys-mcp-secret-1"

    # Revision mismatch -> 409 conflict without PUT
    n_before = len(seen)
    ep_cf = await _err(
        srv,
        "set_system_model_secret",
        secret="sk-sys-mcp-secret-2",
        expected_revision=99,
        slot="embedding",
        api_key="sk-sys-mcp-secret-2",
    )
    assert ep_cf["code"] == "conflict" and len(seen) == n_before + 1

    # Project config + project secret write
    p_got = await _call(srv, "get_project_models_config", project_id=_PID)
    assert p_got["revision"] == 2
    await _call(
        srv,
        "update_project_models_config",
        project_id=_PID,
        body={"expected_revision": 2, "rerank": None},
    )
    assert seen[-1] == (
        "PUT",
        f"/api/v1/projects/{_PID}/models/config",
        {"expected_revision": 2, "rerank": None},
    )

    p_sec = await _call(
        srv,
        "set_project_model_secret",
        project_id=_PID,
        expected_revision=2,
        slot="rerank",
        api_key="sk-prj-mcp-secret-1",
    )
    assert "sk-prj-mcp-secret-1" not in json.dumps(p_sec)
    assert seen[-1][:2] == ("PUT", f"/api/v1/projects/{_PID}/models/config")

    # Binding omitting deployment_mode infers preset mode ("cloud" for openrouter),
    # and contradictory clear_api_key=True is rejected before any HTTP call.
    await _call(
        srv,
        "set_system_model_secret",
        expected_revision=3,
        slot="embedding",
        api_key="sk-infer-mode-1",
        binding={
            "enabled": True,
            "provider_preset": "openrouter",
            "backend": "openai_compat",
            "base_url": "https://openrouter.ai/api/v1",
        },
    )
    assert isinstance(seen[-1][2], dict)
    assert seen[-1][2]["embedding"]["deployment_mode"] == "cloud"

    n_pre_clr = len(seen)
    ep_clr = await _err(
        srv,
        "set_system_model_secret",
        secret="sk-conflict-clear-9",
        expected_revision=3,
        slot="embedding",
        api_key="sk-conflict-clear-9",
        binding={
            "enabled": True,
            "provider_preset": "openrouter",
            "backend": "openai_compat",
            "base_url": "https://openrouter.ai/api/v1",
            "clear_api_key": True,
        },
    )
    assert ep_clr["code"] == "validation_error" and len(seen) == n_pre_clr

    # Echoed secret redacted
    echo_err.append("sk-echo-secret-9")
    ep_echo = await _err(
        srv,
        "set_system_model_secret",
        secret="sk-echo-secret-9",
        expected_revision=3,
        slot="embedding",
        api_key="sk-echo-secret-9",
        binding={
            "enabled": True,
            "deployment_mode": "cloud",
            "provider_preset": "openrouter",
            "backend": "openai_compat",
            "base_url": "https://openrouter.ai/api/v1",
        },
    )
    assert ep_echo["code"] == "validation_error" and "[REDACTED]" in ep_echo["detail"]
