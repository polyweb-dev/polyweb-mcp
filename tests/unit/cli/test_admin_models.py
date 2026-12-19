"""Unit tests for polyweb-admin models CLI commands and secret hygiene."""

from __future__ import annotations

import io
import json
import os
import shlex
import sys
from pathlib import Path

import httpx
from pydantic import SecretStr
from pytest import CaptureFixture, MonkeyPatch

from polyweb.cli.admin import _run
from polyweb.infrastructure import client_credentials as creds
from polyweb.models.client import ProfileConfig, StoredSession

_JWT = "eyJadm.eyJpld.ok"
_T = "2026-12-18T12:00:00Z"
_PID = "11111111-1111-4111-8111-111111111111"
_SYS_RESP = {
    "revision": 4,
    "vault_revision": 2,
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
    "embedding_fingerprint": "fp-abc123",
    "presets": [],
}
_PRJ_RESP = {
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
            "dimensions": 1536,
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
    "latency_ms": 14.5,
    "dimensions": 384,
    "configured_dimensions": 512,
    "dimension_mismatch": True,
    "details": "Embedding probe succeeded (dims=384)",
    "tested_at": _T,
}


async def test_admin_models_cli_commands_and_secret_hygiene(
    tmp_path: Path, monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]
) -> None:
    for k in [k for k in os.environ if k.startswith("POLYWEB_")]:
        monkeypatch.delenv(k, raising=False)
    seen: list[tuple[str, str, object]] = []
    fail_with: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content) if req.content else None
        seen.append((req.method, req.url.path, body))
        if fail_with:
            return httpx.Response(422, json={"detail": f"echoed {fail_with[0]}"})
        if req.url.path.endswith("/discover"):
            return httpx.Response(200, json=_DISC_RESP)
        if req.url.path.endswith("/test-connection"):
            return httpx.Response(200, json=_PROBE_RESP)
        if "/projects/" in req.url.path:
            return httpx.Response(200, json=_PRJ_RESP)
        return httpx.Response(200, json=_SYS_RESP)

    store = creds.FileCredentialStore(tmp_path / "cfg")
    store.upsert_profile(ProfileConfig(name="default", api_url="https://api.test"), activate=True)
    store.save_session("default", StoredSession(access_token=SecretStr(_JWT)))
    tx = httpx.MockTransport(handler)

    async def go(args: str, stdin_text: str = "") -> tuple[int, str, str]:
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin_text))
        rc = await _run(shlex.split(args), store=store, transport=tx)
        cap = capsys.readouterr()
        return rc, cap.out, cap.err

    body_ok = (
        '{"expected_revision":3,"embedding":{"enabled":true,"provider_preset":"openrouter",'
        '"backend":"openai_compat","base_url":"https://openrouter.ai/api/v1"}}'
    )
    body_sec = '{"expected_revision":3,"embedding":{"enabled":true,"api_key":"sk-raw-body"}}'
    bad_cmds = (
        f"models set --body '{body_ok}' --api-key sk-cli-leak",
        f"models set --body '{body_sec}'",
        f"models set --body '{body_ok}' --secret-stdin",
        f"models set --body '{body_ok}' --secret-slot embedding --secret-stdin --secret-env X",
        f"models set --body '{body_ok}' --secret-slot embedding --secret-env MISSING_ENV_VAR",
        f"models set --body '{body_ok}' --secret-slot embedding --clear-secret embedding",
        "models set --body @- --secret-slot embedding --secret-stdin",
        f"models project-set not-a-uuid --body '{body_ok}' --secret-slot embedding --secret-stdin",
        'models test --capability embedding --body \'{"capability":"rerank"}\'',
        'models test --capability embedding --body \'{"api_key":"sk-raw-body"}\'',
    )
    for cmd in bad_cmds:
        rc, out, err = await go(cmd)
        assert rc == 2 and all(s not in out + err for s in ("sk-cli-leak", "sk-raw-body"))
    assert seen == []

    rc, out, err = await go("models show --output text")
    assert rc == 0 and "embedding_fingerprint: fp-abc123" in out and "****1234" in out and not err
    assert seen[-1][:2] == ("GET", "/api/v1/system/models/config")

    monkeypatch.setenv("MODEL_EMB_KEY", "sk-env-model-1")
    rc, out, err = await go(
        f"models set --body '{body_ok}' --secret-slot embedding --secret-env MODEL_EMB_KEY --json"
    )
    assert rc == 0 and "sk-env-model-1" not in out + err
    assert seen[-1][:2] == ("PUT", "/api/v1/system/models/config")
    sent = seen[-1][2]
    assert isinstance(sent, dict) and sent["embedding"]["api_key"] == "sk-env-model-1"

    rc, out, err = await go(
        "models discover --capability embedding --preset openrouter --refresh --output text"
    )
    assert rc == 0 and "openai/text-embedding-3-small" in out and not err
    assert seen[-1] == (
        "POST",
        "/api/v1/system/models/discover",
        {"capability": "embedding", "provider_preset": "openrouter", "refresh": True},
    )

    rc, out, err = await go(
        "models test --capability embedding --query 'hello' --secret-stdin --output text",
        "sk-probe-stdin-2\n",
    )
    assert rc == 0 and "dims=384 [mismatch]" in out and "sk-probe-stdin-2" not in out + err
    assert seen[-1][:2] == ("POST", "/api/v1/system/models/test-connection")
    assert isinstance(seen[-1][2], dict) and seen[-1][2]["api_key"] == "sk-probe-stdin-2"

    rc, out, err = await go(f"models project-show {_PID} --output text")
    assert rc == 0 and "rerank-v3.5" in out and not err
    assert seen[-1][:2] == ("GET", f"/api/v1/projects/{_PID}/models/config")

    p_body = (
        '{"expected_revision":2,"rerank":{"enabled":true,"provider_preset":"cohere",'
        '"backend":"cohere_v2","base_url":"https://api.cohere.com"}}'
    )
    rc, out, err = await go(
        f"models project-set {_PID} --body '{p_body}' --clear-secret rerank --json"
    )
    assert rc == 0 and seen[-1][:2] == ("PUT", f"/api/v1/projects/{_PID}/models/config")
    assert isinstance(seen[-1][2], dict) and seen[-1][2]["rerank"]["clear_api_key"] is True

    # Echoed secrets from API errors are scrubbed
    fail_with.append("sk-env-model-1")
    rc, out, err = await go(
        f"models set --body '{body_ok}' --secret-slot embedding --secret-env MODEL_EMB_KEY"
    )
    assert rc != 0 and "sk-env-model-1" not in out + err and "[REDACTED]" in err
