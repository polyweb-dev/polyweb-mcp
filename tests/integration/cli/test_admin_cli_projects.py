"""End-to-end integration tests for polyweb-admin CLI against real FastAPI and SQLite."""

import io
import json
import os
import shlex
import sys

import httpx

from polyweb.cli import _io
from polyweb.cli.admin import _run
from polyweb.configuration.config import get_settings
from polyweb.infrastructure import client_credentials as creds
from polyweb.persistence.storage import SQLiteRepository
from polyweb.routers.api import create_app
from tests.fixtures.auth import TEMP_PASSWORD, create_temp_user, temp_email


async def test_admin_cli_projects_lifecycle_e2e(tmp_path, auth_secret, monkeypatch, capsys):
    del auth_secret
    keep = {"POLYWEB_AUTH_JWT_SECRET", "POLYWEB_PROVIDER_MOCK_URL"}
    for k in [k for k in os.environ if k.startswith("POLYWEB_") and k not in keep]:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("POLYWEB_ENCRYPTION_KEY", "admin-cli-int-test-key")
    monkeypatch.setenv("POLYWEB_ENCRYPTION_KEY_FILE", str(tmp_path / "master.key"))
    get_settings.cache_clear()
    repo = await SQLiteRepository.open(tmp_path / "admin-cli.db")
    try:
        app = create_app([], repository=repo)
        async with app.router.lifespan_context(app):
            tx, store = httpx.ASGITransport(app=app), creds.FileCredentialStore(tmp_path / "cfg")
            pw, base = "  Admin Pass123!  ", "http://127.0.0.1:8201"
            adm = await create_temp_user(repo, temp_email("adm"), system_admin=True, password=pw)
            mem = await create_temp_user(repo, temp_email("mem"), system_admin=False)
            secs, logs = {pw, TEMP_PASSWORD}, []

            async def go(args, text="", check=True):
                monkeypatch.setattr(sys, "stdin", io.StringIO(text))
                av = shlex.split(args) if isinstance(args, str) else list(args)
                rc = await _run([*av, "--json"], store=store, transport=tx)
                out, err = capsys.readouterr()
                logs.append(out + err)
                if not check:
                    return rc, out, err
                assert rc == 0
                return json.loads(out)

            def track(p):
                s = store.load_session(p)
                assert s and s.access_token and s.refresh_token
                secs.update((s.access_token.get_secret_value(), s.refresh_token.get_secret_value()))

            la = f"auth login --email {adm.email} --api-url {base} --password-stdin"
            assert (await go(la, f"{pw}\n"))["authenticated"]
            track("default")
            st_j, ref = await go("auth status"), await go("auth refresh")
            assert st_j["authenticated"] and st_j["has_refresh_token"] and ref["expires_in"] > 0
            track("default")
            pid = (await go("projects create Alpha --slug alpha"))["id"]
            assert any(p["id"] == pid for p in await go("projects list --system"))
            assert (await go(f"projects access {pid}"))["project_id"] == pid
            assert (await go(f"projects provider-owner {pid}"))["user_id"] == str(adm.id)
            assert (await go("permissions catalog"))["permissions"]
            assert (await go(f"members add {pid} --email {mem.email}"))["user_id"] == str(mem.id)
            assert len(await go(f"members list {pid}")) == 2
            lm = f"auth login --profile mem --email {mem.email} --api-url {base} --password-stdin"
            await go(lm, f"{TEMP_PASSWORD}\n")
            track("mem")
            for d in ("projects list --system", f"projects archive {pid} -y"):
                rc, _, err = await go(f"{d} --profile mem", check=False)
                assert rc == _io.ExitCode.AUTH and json.loads(err)["code"] == "forbidden"
            up = await go(f"members update {pid} {mem.id} --status suspended")
            assert up["status"] == "suspended"
            ch = json.dumps([{"user_id": str(mem.id), "status": "active", "permissions": 12}])
            assert await go(["members", "bulk-update", pid, "--changes", ch])
            assert (await go(f"members remove {pid} {mem.id}", check=False))[0] == 2
            assert (await go(f"members remove {pid} {mem.id} --yes"))["removed"]
            iss = await go(f"api-keys issue {pid} --label ci --scope search.execute")
            ls = await go(f"api-keys list {pid}")
            assert iss["key"].startswith("fs_live_") and len(ls) == 1 and "key" not in ls[0]
            rot = await go(f"api-keys rotate {pid} {iss['id']} --overlap-seconds 0 -y")
            assert rot["rotated_from_id"] == iss["id"] and rot["key"].startswith("fs_live_")
            assert (await go(f"api-keys revoke {pid} {rot['id']} --yes"))["revoked"]
            assert (await go(f"projects archive {pid} -y"))["status"] == "archived"
            assert all(p["id"] != pid for p in await go("projects list --active-only"))
            assert (await go("auth logout"))["logged_out"]
            assert not (await go("auth status"))["authenticated"]
            assert all(sec not in "\n".join(logs) for sec in secs)
    finally:
        await repo.close()
        get_settings.cache_clear()
