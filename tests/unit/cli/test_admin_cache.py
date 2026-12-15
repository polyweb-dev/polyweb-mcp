"""Unit tests for polyweb-admin cache CLI commands and secret hygiene."""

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
_T = "2026-12-12T12:00:00Z"
_CFG = {
    "revision": 3,
    "config": {"classifier_backend": "systemone_http", "classifier_base_url": "http://127.0.0.1:9"},
    "embedding_fingerprint": "fp-1",
    "secrets": {
        "qdrant_configured": False,
        "embedding_configured": True,
        "rerank_configured": False,
        "classifier_configured": True,
    },
    "namespace_reset_notice": True,
}
_PROBE = {
    "target": "embedding",
    "ok": True,
    "latency_ms": 8.5,
    "detail": "ready",
    "detected_dimensions": 384,
    "configured_dimensions": 512,
    "dimension_mismatch": True,
    "tested_at": _T,
}
_CLF = {
    "category": "evergreen",
    "sub_category": "encyclopedic",
    "recommended_ttl_seconds": 86400,
    "confidence": 0.94,
    "source": "systemone_http",
    "reason": "timeless query",
    "cacheable": True,
    "inference_ms": 11.2,
    "cacheable_score": 0.91,
    "model": "typesafe/jev-1.14",
}


async def test_admin_cache_cli_commands_and_secret_hygiene(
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
        if req.url.path.endswith("/config"):
            return httpx.Response(200, json=_CFG)
        if req.url.path.endswith("/test-connection"):
            return httpx.Response(200, json=_PROBE)
        return httpx.Response(200, json=_CLF)

    store = creds.FileCredentialStore(tmp_path / "cfg")
    store.upsert_profile(ProfileConfig(name="default", api_url="https://api.test"), activate=True)
    store.save_session("default", StoredSession(access_token=SecretStr(_JWT)))
    tx = httpx.MockTransport(handler)

    async def go(args: str, stdin_text: str = "") -> tuple[int, str, str]:
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin_text))
        rc = await _run(shlex.split(args), store=store, transport=tx)
        cap = capsys.readouterr()
        return rc, cap.out, cap.err

    body_ok = '{"expected_revision":2,"config":{}}'
    body_sec = '{"expected_revision":2,"config":{},"classifier_api_key":"sk-raw-body"}'
    c_set = f"cache config-set --body '{body_ok}'"
    bad_cmds = (
        f"{c_set} --api-key sk-cli-leak",
        f"{c_set} --secret sk-cli-leak",
        f"cache config-set --body '{body_sec}'",
        f"{c_set} --secret-stdin",
        f"{c_set} --secret-slot classifier --secret-stdin --secret-env X",
        f"{c_set} --secret-slot classifier --secret-env MISSING_ENV_VAR",
        f"{c_set} --secret-slot classifier --clear-secret classifier",
        "cache config-set --body @- --secret-slot classifier --secret-stdin",
        'cache test-connection --target classifier --body \'{"classifier_api_key":"sk-raw-body"}\'',
        'cache test-connection --target classifier --body \'{"target":"rerank"}\'',
    )
    for cmd in bad_cmds:
        rc, out, err = await go(cmd)
        assert rc == 2 and all(s not in out + err for s in ("sk-cli-leak", "sk-raw-body"))
    assert seen == []

    rc, out, err = await go("cache config-get --output text")
    assert rc == 0 and "classifier=True" in out and "embedding_fingerprint: fp-1" in out and not err
    rc, out, _ = await go("cache config-get --json")
    assert rc == 0 and json.loads(out)["secrets"]["classifier_configured"] is True

    monkeypatch.setenv("CACHE_CLF_KEY", "sk-env-secret-1")
    rc, out, err = await go(
        f"cache config-set --body '{body_ok}' --secret-slot classifier"
        " --secret-env CACHE_CLF_KEY --clear-secret qdrant --json"
    )
    assert rc == 0 and "sk-env-secret-1" not in out + err
    assert seen[-1][:2] == ("PUT", "/api/v1/system/cache/config")
    sent_cfg = seen[-1][2]
    assert isinstance(sent_cfg, dict) and sent_cfg["classifier_api_key"] == "sk-env-secret-1"
    assert sent_cfg["clear_qdrant_api_key"] is True

    cfg_file = tmp_path / "cache.json"
    cfg_file.write_text(body_ok, encoding="utf-8")
    rc, out, err = await go(
        f"cache config-set --body @{cfg_file} --secret-slot embedding --secret-stdin --json",
        "sk-stdin-secret-2\n",
    )
    assert rc == 0 and "sk-stdin-secret-2" not in out + err
    assert isinstance(seen[-1][2], dict) and seen[-1][2]["embedding_api_key"] == "sk-stdin-secret-2"

    rc, out, err = await go(
        'cache test-connection --target embedding --body \'{"embedding_base_url":"https://e.io"}\''
        " --secret-stdin --output text",
        "sk-probe-secret-3",
    )
    assert rc == 0 and "dims=384/512 [mismatch]" in out and "sk-probe-secret-3" not in out + err
    assert seen[-1] == (
        "POST",
        "/api/v1/system/cache/test-connection",
        {
            "target": "embedding",
            "embedding_base_url": "https://e.io",
            "embedding_api_key": "sk-probe-secret-3",
        },
    )

    rc, out, err = await go(
        'cache classify "what is tcp" --backend systemone_http --operation fetch --output text'
    )
    assert rc == 0 and "evergreen/encyclopedic" in out and "typesafe/jev-1.14" in out and not err
    assert seen[-1] == (
        "POST",
        "/api/v1/system/cache/systemone/classify",
        {"query": "what is tcp", "backend": "systemone_http", "operation": "fetch"},
    )

    fail_with.append("sk-env-secret-1")
    rc, out, err = await go(
        f"cache config-set --body '{body_ok}' --secret-slot classifier --secret-env CACHE_CLF_KEY"
    )
    assert rc != 0 and "sk-env-secret-1" not in out + err and "[REDACTED]" in err
