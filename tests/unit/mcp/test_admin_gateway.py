"""Unit tests for Admin MCP progressive discovery gateway and hardening."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from jsonschema import Draft7Validator, Draft202012Validator
from mcp.server.fastmcp import FastMCP
from pydantic import SecretStr

from polyweb.infrastructure.client_credentials import FileCredentialStore
from polyweb.mcp.admin_gateway import _strip_confirm, build_progressive_server
from polyweb.mcp.admin_policy import (
    AdminMcpPolicy,
    AdminToolMode,
    AdminToolset,
    normalize_server_tools,
)
from polyweb.mcp.admin_server import AdminMcpConfig, create_admin_server
from tests.unit.mcp.test_admin_mcp_projects_vault import _call, _err

_URL = "http://127.0.0.1:8001"
_JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyIn0.sig"


def _assert_valid_schemas(tools: list[object]) -> None:
    for tool in tools:
        schema = tool.inputSchema  # type: ignore[attr-defined]
        raw = json.dumps(schema)
        assert tool.outputSchema is None  # type: ignore[attr-defined]
        assert not any(k in raw for k in ('"nullable"', '"title"', '"default": null', '"$ref"'))
        Draft202012Validator.check_schema(schema)
        Draft7Validator.check_schema(schema)


async def test_progressive_policy_surface_annotations_and_schema_validity() -> None:
    def _mk(**kw: object):
        return create_admin_server(AdminMcpConfig(policy=AdminMcpPolicy(**kw)))

    def_tools = {t.name: t for t in await _mk().list_tools()}
    assert set(def_tools) == {"admin_discover", "admin_read", "admin_write", "admin_destructive"}
    _assert_valid_schemas(list(def_tools.values()))
    ann = {k: v.annotations for k, v in def_tools.items()}
    assert ann["admin_discover"].readOnlyHint and ann["admin_read"].readOnlyHint
    assert ann["admin_read"].openWorldHint and ann["admin_destructive"].destructiveHint
    assert not ann["admin_write"].readOnlyHint and not ann["admin_write"].destructiveHint
    assert _strip_confirm({"properties": {"confirm": {}}, "required": ["confirm"]}) == {
        "properties": {}
    }
    assert _strip_confirm(
        {"properties": {"id": {}, "confirm": {}}, "required": ["id", "confirm"]}
    ) == {
        "properties": {"id": {}},
        "required": ["id"],
    }
    props = def_tools["admin_discover"].inputSchema["properties"]
    assert props["safety"]["enum"] == ["read", "write", "destructive", None]
    assert None in props["domain"]["enum"]

    samples = {
        "admin_discover": {"domain": None, "query": None, "actions": None, "safety": None},
        "admin_read": {"action": "whoami", "params": None},
        "admin_write": {"action": "update_provider", "params": None},
        "admin_destructive": {"action": "archive_project", "params": None, "confirm": False},
    }
    for name, payload in samples.items():
        Draft202012Validator(def_tools[name].inputSchema).validate(payload)
        Draft7Validator(def_tools[name].inputSchema).validate(payload)

    ro_tools = {t.name: t for t in await _mk(read_only=True, allow_secret_writes=True).list_tools()}
    assert set(ro_tools) == {"admin_discover", "admin_read"}
    assert "safety" not in ro_tools["admin_discover"].inputSchema["properties"]

    nd = {t.name for t in await _mk(allow_destructive=False).list_tools()}
    assert nd == {"admin_discover", "admin_read", "admin_write"}

    auth_ts = {t.name: t for t in await _mk(toolsets=frozenset({AdminToolset.AUTH})).list_tools()}
    assert set(auth_ts) == {"admin_discover", "admin_read"}
    assert auth_ts["admin_read"].annotations.openWorldHint is False
    assert auth_ts["admin_discover"].inputSchema["properties"]["domain"]["enum"] == ["auth", None]

    empty_kw = {"toolsets": frozenset({AdminToolset.RETENTION}), "allow_destructive": False}
    assert {t.name for t in await _mk(**empty_kw).list_tools()} == {"admin_discover"}

    # Fail closed if any staging tool lacks safety policy metadata
    raw_staging = FastMCP("polyweb-admin")

    @raw_staging.tool(name="unregistered_mutator")
    async def _unregistered() -> dict[str, bool]:
        return {"ok": True}

    normalize_server_tools(raw_staging)
    with pytest.raises(RuntimeError, match="missing safety policy metadata"):
        build_progressive_server(raw_staging, host="127.0.0.1", stateless_http=False, version="0")

    s_dir = create_admin_server(
        AdminMcpConfig(policy=AdminMcpPolicy(), tool_mode=AdminToolMode.DIRECT)
    )
    dir_tools = await s_dir.list_tools()
    assert len(dir_tools) == 86
    _assert_valid_schemas(dir_tools)


async def test_progressive_discover_dispatch_policy_and_secret_hygiene(tmp_path: Path) -> None:
    pid, seen = str(uuid4()), []
    proj = {
        "id": pid,
        "account_id": str(uuid4()),
        "name": "Alpha",
        "slug": "alpha",
        "status": "active",
        "created_by": str(uuid4()),
        "created_at": "2026-01-01T00:00:00Z",
        "version": 1,
    }
    psr = {
        "provider_id": "exa",
        "enabled": False,
        "enable_mask": 7,
        "support_mask": 7,
        "health": "healthy",
        "circuit_breaker": {"state": "closed", "updated_at": "2026-01-01T00:00:00Z"},
        "secret_presence": "configured",
    }

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.method, req.url.path, json.loads(req.content) if req.content else None))
        if req.url.path.endswith("/archive"):
            return httpx.Response(200, json=proj | {"status": "archived"})
        if req.url.path.endswith("/projects"):
            return httpx.Response(200, json=[proj])
        if req.url.path.endswith("/providers/exa"):
            return httpx.Response(200, json=psr)
        return httpx.Response(200, json={"status": "ok"})

    cfg = AdminMcpConfig(
        _URL,
        credential_store=FileCredentialStore(tmp_path / "cfg"),
        environ={"POLYWEB_ADMIN_TOKEN": _JWT},
        transport=httpx.MockTransport(handler),
        policy=AdminMcpPolicy(),
    )
    srv = create_admin_server(cfg)

    d_prov = await _call(srv, "admin_discover", domain="providers", include_schema=True)
    assert d_prov["count"] == 6 and all("params" in a for a in d_prov["actions"])
    names_vault = {
        a["action"] for a in (await _call(srv, "admin_discover", domain="vault"))["actions"]
    }
    assert "list_vault_keys" in names_vault and "create_vault_key" not in names_vault
    d_trunc = await _call(srv, "admin_discover", include_schema=True)
    assert d_trunc["truncated"] is True and len(d_trunc["actions"]) == 12
    assert (await _call(srv, "admin_discover", query="circuit breaker"))["count"] >= 1
    assert (await _call(srv, "admin_discover", query="provider nonexistent_word"))["count"] >= 1
    assert (await _call(srv, "admin_discover", query="   "))["count"] == 86

    leaked = (
        "fs_live_secret_111",
        "sk_live_secret_222",
        "pk_test_secret_333",
        "ghp_secret_444",
        "tvly_secret_555",
    )
    d_exact = await _call(
        srv,
        "admin_discover",
        actions=["archive_project", "archive_project", "create_vault_key", *leaked],
    )
    assert d_exact["count"] == 1 and len(d_exact["actions"]) == 1
    assert "confirm" not in d_exact["actions"][0]["params"]["properties"]
    assert d_exact["not_found"] == ["create_vault_key", "?", "?", "?", "?", "?"]
    assert all(tok not in json.dumps(d_exact) for tok in leaked)

    assert (await _call(srv, "admin_read", action="list_projects"))["items"][0]["id"] == pid
    res_up = await _call(
        srv,
        "admin_write",
        action="update_provider",
        params={"provider_id": "exa", "body": {"enabled": False}},
    )
    assert res_up["enabled"] is False

    n0 = len(seen)
    e_wrong = await _err(srv, "admin_read", action="update_provider", params={})
    assert e_wrong["code"] == "validation_error" and "admin_write" in e_wrong["detail"]
    e_sec = await _err(srv, "admin_write", action="create_vault_key", params={})
    assert (
        e_sec["code"] == "policy_denied"
        and "create_vault_key" not in e_sec["detail"].split(";")[1:]
    )
    for tok in leaked:
        e_tok = await _err(srv, "admin_write", secret=tok, action=tok, params={})
        assert e_tok["code"] == "policy_denied" and "(invalid)" in e_tok["detail"]

    e_cf0 = await _err(
        srv, "admin_destructive", action="archive_project", params={"project_id": pid}
    )
    assert e_cf0["code"] == "confirmation_required"
    e_smug = await _err(
        srv,
        "admin_destructive",
        action="archive_project",
        params={"project_id": pid, "confirm": True},
        confirm=False,
    )
    assert e_smug["code"] == "confirmation_required"
    for bad_c in (1, "true", None):
        e_bad = await _err(
            srv,
            "admin_destructive",
            action="archive_project",
            params={"project_id": pid},
            confirm=bad_c,
        )
        assert e_bad["code"] == "validation_error" and e_bad["detail"] == "invalid input parameters"

    sec = "sk-smuggle-prog-999"
    bad_body = {"expected_revision": 1, "config": {}, "classifier_api_key": sec}
    e_sm = await _err(
        srv,
        "admin_write",
        secret=sec,
        action="update_system_cache_config",
        params={"body": bad_body},
    )
    assert e_sm["code"] == "validation_error" and sec not in json.dumps(e_sm) and len(seen) == n0
    arc_kw = {"action": "archive_project", "params": {"project_id": pid}, "confirm": True}
    assert (await _call(srv, "admin_destructive", **arc_kw))["status"] == "archived"

    custom = FastMCP("polyweb-admin")

    @custom.tool(name="typed_result")
    async def _typed() -> dict[str, object]:
        return {"id": uuid4(), "when": datetime.now(UTC), "secret": SecretStr("sk-hidden-888")}

    normalize_server_tools(custom)
    content, structured = await custom.call_tool("typed_result", {})
    assert "sk-hidden-888" not in content[0].text and structured["secret"] == "[REDACTED]"
    assert json.loads(content[0].text) == structured
    with pytest.raises(ValueError):
        AdminToolMode("invalid")
