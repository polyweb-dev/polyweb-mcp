"""Unit tests for polyweb-admin CLI core, auth, projects, members, and api-keys."""

import io
import json
import os
import shlex
import sys
from datetime import UTC, datetime
from urllib.parse import parse_qs
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from polyweb.cli import _io
from polyweb.cli.admin import _run, main
from polyweb.infrastructure import client_credentials as creds
from polyweb.models.client import ProfileConfig, StoredSession

_NOW, _R = datetime(2026, 12, 12, 12, 0, tzinfo=UTC).isoformat(), httpx.Response


def _mk(tmp_path, mp, capsys, handler, seed=False, jwt="eyJadm.eyJpld.ok", api_key=None):
    for k in [k for k in os.environ if k.startswith("POLYWEB_")]:
        mp.delenv(k, raising=False)
    st = creds.FileCredentialStore(tmp_path / "cfg")
    if seed:
        st.upsert_profile(ProfileConfig(name="default", api_url="https://api.test"), activate=True)
        ak = SecretStr(api_key) if api_key else None
        s = StoredSession(access_token=SecretStr(jwt), refresh_token=SecretStr("r1"), api_key=ak)
        st.save_session("default", s)
    tx = httpx.MockTransport(handler)

    async def go(a, t=tx):
        av = shlex.split(a) if isinstance(a, str) else list(a)
        return await _run(av, store=st, transport=t), *capsys.readouterr()

    return st, go


def test_admin_cli_entrypoint_and_json_value(tmp_path, monkeypatch, capsys):
    with pytest.raises(SystemExit) as se:
        main(["--help"])
    assert se.value.code == 0 and "polyweb-admin" in capsys.readouterr().out
    monkeypatch.setattr(sys, "stdin", io.StringIO('[{"a": 1}]'))
    (fp := tmp_path / "a.json").write_text('{"k": 1}', encoding="utf-8")
    want = [[1], [{"a": 1}], {"k": 1}]
    assert [_io.parse_json_value(v, flag="-x") for v in ("[1]", "@-", f"@{fp}")] == want
    for bad in ("", "{bad", f"@{tmp_path / 'missing.json'}"):
        with pytest.raises(_io.CliUsageError):
            _io.parse_json_value(bad, flag="-x")


async def test_admin_auth_cli_flows(tmp_path, monkeypatch, capsys):
    mp, uid, seen = monkeypatch, str(uuid4()), []
    pw, t1, r1, t2, r2 = "  pw space  ", "eyJa.eyJb.c1", "ref_sec_1", "eyJa.eyJb.c2", "ref_sec_2"
    tb = {"token_type": "bearer", "expires_in": 900, "refresh_expires_in": 3600}
    tk2 = tb | {"access_token": t2, "refresh_token": r2, "expires_in": 600}
    rt = {"/auth/jwt/login": (200, tb | {"access_token": t1, "refresh_token": r1})}
    rt |= {"/auth/jwt/refresh": (200, tk2), "/auth/jwt/logout": (204, None)}
    rt["/users/me"] = (200, {"id": uid, "email": "a@e.com", "is_active": True, "is_verified": True})

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.url.path, req.headers.get("authorization"), req.content.decode()))
        c, b = rt.get(req.url.path, (200, {"rollout_state": "strict", "permissions": ["p.c"]}))
        return _R(c) if b is None else _R(c, json=b)

    st, go = _mk(tmp_path, mp, capsys, handler)

    u = "auth login --email a@e.com --api-url"
    bs = f"auth status|auth status --profile ''|auth status --api-url ''|{u} http://r.test"
    bs += f"|auth login --email '' --api-url https://a.test|{u} https://a.test --password-env NO"
    bs += f"|{u} https://a.test --password-stdin --password-env PW"
    for cmd in bs.split("|"):
        assert (await go(cmd))[0] == _io.ExitCode.USAGE
    for bad in ("auth login --email a@e.com --password=s1", "auth status -p x --token=t9"):
        rc, _, err = await go(bad)
        assert rc == 2 and "s1" not in err and "t9" not in err
    assert "no profiles configured" in (await go("auth profiles --output text"))[1]
    mp.setenv(creds.ENV_ADMIN_TOKEN, "eyJstale.eyJenv.tok")
    mp.setattr(sys, "stdin", io.StringIO(f"{pw}\r\n"))
    lc = f"{u} http://r.test:8201 --allow-insecure-http --profile work --activate --password-stdin"
    rc, out, err = await go(f"{lc} --json")
    assert rc == 0 and json.loads(out)["permissions_count"] == 1
    assert parse_qs(seen[0][2])["password"] == [pw] and seen[1][1] == f"Bearer {t1}"
    assert all(s not in out + err for s in (pw, t1, r1)) and st.active_profile_name() == "work"
    mp.delenv(creds.ENV_ADMIN_TOKEN)
    mp.setenv("ADMIN_PW", pw)
    rc, out, err = await go("auth login --email a@e.com --password-env ADMIN_PW --output text")
    assert rc == 0 and "logged in as a@e.com" in out and all(s not in out + err for s in (pw, t1))
    rc, out, err = await go("auth status --output text")
    assert rc == 0 and "authenticated: true" in out and "p.c" in out and t1 not in out + err
    rc, out, err = await go("auth refresh --json")
    assert rc == 0 and json.loads(out)["expires_in"] == 600 and t2 not in out + err
    assert r2 not in out + err and "logged out" in (await go("auth logout --output text"))[1]
    assert not json.loads((await go("auth status --json"))[1])["authenticated"]
    mp.setenv(creds.ENV_ADMIN_TOKEN, "fs_live_reject_me")
    assert (await go("auth status --json"))[0] == _io.ExitCode.AUTH
    mp.setenv(creds.ENV_ADMIN_TOKEN, t1)
    assert json.loads((await go("auth status --json"))[1])["auth_source"] == "env_token"
    t4, t5 = (httpx.MockTransport(lambda _r, c=c: _R(c, json={"detail": "x"})) for c in (401, 500))
    assert not json.loads((await go("auth status --json", t4))[1])["authenticated"]
    assert (await go("auth status --json", t5))[0] == _io.ExitCode.ERROR
    mp.delenv(creds.ENV_ADMIN_TOKEN)
    assert "* work  http://r.test:8201" in (await go("auth profiles --output text"))[1]
    assert (await go("auth use missing"))[0] == 4 and (await go("auth use ../bad"))[0] == 2
    assert (await go("auth use work --json"))[0] == 0
    mp.setattr(sys, "stdin", io.StringIO(""))
    rc, _, err = await go("auth delete work --json")
    assert rc == 2 and json.loads(err)["code"] == "confirmation_required"
    tty_in = io.StringIO("n\n")
    tty_in.isatty = lambda: True
    mp.setattr(sys, "stdin", tty_in)
    assert (await go("auth delete work"))[0] == 2 and (await go("auth delete work --yes"))[0] == 0
    assert (await go("auth delete work --yes"))[0] == _io.ExitCode.NOT_FOUND
    mp.setattr(st, "list_profiles", lambda: (_ for _ in ()).throw(PermissionError("ro")))
    assert (await go("auth profiles --json"))[0] == 2


async def test_admin_projects_members_and_api_keys_cli(tmp_path, monkeypatch, capsys):
    jwt, pid, uid, aid = "eyJadm.eyJpld.ok", str(uuid4()), str(uuid4()), str(uuid4())
    kid, kid2, raw1, raw2 = str(uuid4()), str(uuid4()), "fs_live_once_111", "fs_live_once_222"
    seen, state = [], {"no_owner": False, "empty": True}
    proj = {"id": pid, "account_id": aid, "name": "Alpha", "slug": "alpha", "status": "active"}
    proj |= {"created_by": uid, "created_at": _NOW, "version": 1}
    mem = {"project_id": pid, "user_id": uid, "email": "u@e.com", "status": "active", "version": 1}
    mem |= {"roles": ["project_member"], "permissions": 15, "provider_owner": True}
    bk = {"id": kid, "project_id": pid, "label": "ci", "prefix": "fs_live_on", "status": "active"}
    bk |= {"scopes": ["search.execute"], "created_by": uid, "created_at": _NOW, "expires_at": None}
    acc = {"project_id": pid, "permissions": ["project.read"], "roles": ["project_admin"]}
    cat = {"permissions": [{"bit": 1, "key": "search", "action": "search.execute"}]}
    tr = {"user_id": uid, "unassigned_pools": [{"pool_id": str(uuid4()), "label": "p1"}]}
    static = {"/archive": proj | {"status": "archived"}, "/access": acc | {"policy_revision": 2}}
    static["/project-catalog"] = cat | {"presets": [{"key": "std", "permissions": 15}]}

    def handler(req: httpx.Request) -> httpx.Response:
        b = json.loads(req.content.decode()) if req.content else None
        p, m, h = req.url.path, req.method, req.headers.get("authorization")
        seen.append((m, p, req.url.query.decode(), h, b))
        ow = None if state["no_owner"] else {"user_id": uid, "username": "alice"}
        for suf, val in static.items():
            if p.endswith(suf):
                return _R(200, json=val)
        if p in {"/api/v1/projects", "/api/v1/system/projects"}:
            body = proj if m == "POST" else ([] if state["empty"] else [proj])
            return _R(201 if m == "POST" else 200, json=body)
        if p.endswith("/provider-owner"):
            return _R(200, json=tr if m == "POST" else ow)
        if p.endswith("/members"):
            return _R(201 if m == "POST" else 200, json=mem if m == "POST" else [mem])
        if p.endswith("/members/bulk") or (f"/members/{uid}" in p and m == "PATCH"):
            return _R(200, json=[mem] if p.endswith("/bulk") else mem | {"status": "suspended"})
        if p.endswith("/api-keys"):
            return _R(201, json=bk | {"key": raw1}) if m == "POST" else _R(200, json=[bk])
        rot = bk | {"id": kid2, "rotated_from_id": kid, "key": raw2}
        return _R(201, json=rot) if p.endswith("/rotate") else _R(204)

    _, go = _mk(tmp_path, monkeypatch, capsys, handler, seed=True, jwt=jwt, api_key="fs_live_no")
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    assert "no projects" in (await go("projects list --output text"))[1]
    state["empty"] = False
    assert (await go("projects list --active-only --system --json"))[0] == 0
    assert seen[-1][1:4] == ("/api/v1/system/projects", "include_archived=false", f"Bearer {jwt}")
    kp = f"api-keys issue {pid} --label ci"
    bs = f"projects create X --admin-email a@e.com --admin-user-id {uid}|projects archive bad"
    bs += f"|projects archive {pid}|projects transfer-owner {pid} --user-id {uid}"
    bs += f"|members update {pid} {uid}|members remove {pid} {uid}|api-keys rotate {pid} {kid}"
    bs += f"|api-keys revoke {pid} {kid}|{kp} --expires-at 2099-01-01T00:00:00Z --no-expiry"
    bs += f"|{kp} --expires-at 2020-01-01T00:00:00Z"
    for c in [*bs.split("|"), ["members", "bulk-update", pid, "--changes", "42"]]:
        assert (await go(c))[0] == _io.ExitCode.USAGE
    ok_s = "projects create Alpha --slug alpha --admin-email a@e.com=created"
    ok_s += f"|--yes projects archive {pid}=archived project|projects access {pid}=rev=2"
    ok_s += f"|projects provider-owner {pid}=alice|members list {pid}=[owner]"
    ok_s += f"|projects transfer-owner {pid} --user-id {uid} -y=unassigned_pools=1"
    ok_s += f"|members add {pid} --email u@e.com --role project_admin --permissions 15=added"
    ok_s += f"|permissions catalog=search.execute|api-keys list {pid}={kid}"
    for pair in ok_s.split("|"):
        cmd, want = pair.split("=", 1)
        rc, out, _ = await go(f"{cmd} --output text")
        assert rc == 0 and want in out
    state["no_owner"] = True
    assert (await go(f"projects provider-owner {pid} --json"))[1].strip() == "null"
    assert "no provider owner" in (await go(f"projects provider-owner {pid} --output text"))[1]
    assert (await go(f"members update {pid} {uid} --status suspended --output text"))[0] == 0
    assert seen[-1][4] == {"status": "suspended"}
    (bf := tmp_path / "c.json").write_text(json.dumps([{"user_id": uid, "permissions": 12}]))
    assert (await go(["members", "bulk-update", pid, "--changes", f"@{bf}", "--json"]))[0] == 0
    assert (await go(f"members remove {pid} {uid} --yes"))[0] == 0
    rc, out, _ = await go(f"--output text api-keys list {pid} --json")
    assert rc == 0 and json.loads(out)[0]["id"] == kid and raw1 not in out
    rc, out, err = await go(f"{kp} --scope search.execute --no-expiry --output text")
    assert rc == 0 and "Store this key securely" in err and f"key: {raw1}" in out
    assert seen[-1][4] == {"label": "ci", "scopes": ["search.execute"], "expires_at": None}
    rc, out, err = await go(f"{kp} --compact")
    assert rc == 0 and not err and "\n" not in out.strip() and json.loads(out)["key"] == raw1
    assert "expires_at" not in seen[-1][4]
    rot_cmd = f"api-keys rotate {pid} {kid} --overlap-seconds 0 --no-expiry -y --output text"
    rc, out, err = await go(rot_cmd)
    assert rc == 0 and "Store this key securely" in err and f"key: {raw2}" in out and kid in out
    assert seen[-1][4] == {"overlap_seconds": 0, "expires_at": None}
    assert json.loads((await go(f"api-keys revoke {pid} {kid} --yes --json"))[1])["revoked"]
    assert all(req[3] == f"Bearer {jwt}" for req in seen)
