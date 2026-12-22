"""Unit tests for polyweb-admin CLI describe, --schema, tidy help, and hardening."""

from __future__ import annotations

import io
import json
import shlex
import sys
from pathlib import Path
from uuid import uuid4

import httpx
from jsonschema import Draft7Validator, Draft202012Validator
from pydantic import SecretStr
from pytest import CaptureFixture, MonkeyPatch

from polyweb.cli import _io, admin, admin_describe
from polyweb.infrastructure import client_credentials as creds
from polyweb.models.client import ProfileConfig, StoredSession


def _collect_prop_names(node: object) -> set[str]:
    names: set[str] = set()
    if isinstance(node, dict):
        if isinstance(props := node.get("properties"), dict):
            names.update(props)
            for v in props.values():
                names.update(_collect_prop_names(v))
        if isinstance(req := node.get("required"), list):
            names.update(str(r) for r in req)
        for k, v in node.items():
            if k not in {"properties", "required", "default", "const", "enum", "examples"}:
                names.update(_collect_prop_names(v))
    elif isinstance(node, list):
        for item in node:
            names.update(_collect_prop_names(item))
    return names


async def test_admin_cli_describe_schema_tidy_help_and_safe_errors(
    tmp_path: Path, monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]
) -> None:
    store = creds.FileCredentialStore(tmp_path / "cfg")
    store.upsert_profile(ProfileConfig(name="default", api_url="https://api.test"), activate=True)
    store.save_session("default", StoredSession(access_token=SecretStr("eyJadm.eyJpld.ok")))
    tx = httpx.MockTransport(lambda _r: httpx.Response(200, json=[]))

    async def go(args: str) -> tuple[int, str, str]:
        monkeypatch.setattr(sys, "stdin", io.StringIO(""))
        rc = await admin._run(shlex.split(args), store=store, transport=tx)
        cap = capsys.readouterr()
        return rc, cap.out, cap.err

    # 1. Tidy help suppresses repeated global flags and shows -y only on destructive commands
    rc, out, _ = await go("settings system-set --help")
    assert rc == 0 and "--body" in out and "--schema" in out
    assert "--api-url" not in out and "--yes" not in out
    rc, out_arc, _ = await go("projects archive --help")
    assert rc == 0 and "--yes" in out_arc and "--api-url" not in out_arc
    rc, out_ls, _ = await go("projects list --help")
    assert rc == 0 and "--yes" not in out_ls and "--api-url" not in out_ls

    # 2. describe catalog, richer keyword search, and truncation cap on --include-schema
    rc, out, err = await go("describe")
    assert rc == 0 and not err and "\n" not in out.strip()
    catalog = json.loads(out)
    assert catalog["count"] >= 90
    by_cmd = {c["command"]: c for c in catalog["commands"]}
    assert by_cmd["projects archive"]["destructive"] is True
    assert by_cmd["settings system-set"]["has_body"] is True
    assert "destructive" not in by_cmd["projects list"]

    rc, out_cb, _ = await go('describe --query "circuit breaker"')
    assert rc == 0 and "providers reset-breaker" in {
        c["command"] for c in json.loads(out_cb)["commands"]
    }
    rc, out_cap, _ = await go("describe --include-schema")
    cap_data = json.loads(out_cap)
    assert rc == 0 and cap_data["truncated"] is True and len(cap_data["commands"]) == 12

    # 3. All 17 body commands emit valid Draft 2020-12/Draft 7 schemas with no secret/injected keys
    assert len(admin_describe.BODY_COMMANDS) == 17
    stripped_checks = {
        "providers update": {"priority"},
        "limits update": {"provider", "operation", "auth_mode"},
        "cache test-connection": {"target"},
        "cache project-models-test": {"target"},
        "models test": {"capability"},
    }
    for cmd in sorted(admin_describe.BODY_COMMANDS):
        rc, out_sc, err = await go(f"{cmd} --schema")
        assert rc == 0 and not err and "\n" not in out_sc.strip(), cmd
        sc = json.loads(out_sc)
        bs = sc["body_schema"]
        raw = json.dumps(bs)
        assert not any(k in raw for k in ('"nullable"', '"title"', '"default": null', '"$ref"'))
        Draft202012Validator.check_schema(bs)
        Draft7Validator.check_schema(bs)
        all_keys = _collect_prop_names(bs)
        secrets = {
            k
            for k in all_keys
            if k == "api_key" or (k.endswith("_api_key") and not k.startswith("clear_"))
        }
        assert not secrets, f"{cmd} leaked secret fields in --schema: {secrets}"
        if forbidden := stripped_checks.get(cmd):
            assert not (forbidden & all_keys), (
                f"{cmd} leaked disallowed fields: {forbidden & all_keys}"
            )

    # 4. --schema validation, --help precedence, describe passthrough, and secret-flag rejection
    rc, out_p, _ = await go(f"projects archive {uuid4()} --schema")
    assert rc == 0 and json.loads(out_p)["destructive"] is True
    rc, out_h, _ = await go("settings system-set --schema --help")
    assert rc == 0 and "usage:" in out_h and '"body_schema"' not in out_h
    rc, out_ds, _ = await go("describe settings system-set --schema")
    assert rc == 0 and json.loads(out_ds)["command"] == "settings system-set"
    for bad in (
        "settings system-set --schema --bogus-flag",
        "settings system-set --schema --output invalidfmt",
        "settings system-set --schema --output=invalidfmt",
        "--output --schema",
        "settings system-set --schema --json --compact",
    ):
        rc_b, _, _ = await go(bad)
        assert rc_b == _io.ExitCode.USAGE, bad
    rc, out_s, err_s = await go("settings system-set --schema --api-key sk-leak-999")
    assert rc == _io.ExitCode.USAGE and "sk-leak-999" not in out_s + err_s

    # 5. Compact non-TTY default vs explicit --json
    rc, out_c, _ = await go("projects list")
    assert rc == 0 and "\n" not in out_c.strip() and json.loads(out_c) == []
    rc, out_j, _ = await go("describe settings --json")
    assert rc == 0 and "\n" in out_j.strip()

    # 6. Actionable secret-safe errors (H2: zero secret echo on crafted choices or unknown paths)
    rc, _, err_req = await go("settings system-set")
    assert rc == _io.ExitCode.USAGE and "--body" in json.loads(err_req)["detail"]
    rc, _, err_ch = await go("models discover --capability 'x (choose from sk-secret-echo-777'")
    assert rc == _io.ExitCode.USAGE and "sk-secret-echo-777" not in err_ch
    assert "(choose from" in json.loads(err_ch)["detail"]
    for bad_path, secret in (
        ("sk-secret-echo-888 --schema", "sk-secret-echo-888"),
        ("settings sk-secret-echo-889 --schema", "sk-secret-echo-889"),
        ("describe sk-secret-echo-999", "sk-secret-echo-999"),
    ):
        rc_p, out_p, err_p = await go(bad_path)
        assert rc_p == _io.ExitCode.USAGE and secret not in out_p + err_p
