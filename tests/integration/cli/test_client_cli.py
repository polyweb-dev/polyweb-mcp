"""Integration tests for the polyweb CLI against a real FastAPI app and SQLite DB."""

import io
import json
import os
import shlex
import sys

import httpx

from polyweb.cli import _io
from polyweb.cli.client import _run
from polyweb.configuration.config import get_settings
from polyweb.infrastructure import client_credentials as creds
from polyweb.persistence.storage import SQLiteRepository
from polyweb.routers.api import create_app
from tests.fixtures.api_keys import issue_project_key
from tests.fixtures.auth import create_temp_user, login_service, temp_email
from tests.fixtures.execution import bind_existing_project


async def test_cli_end_to_end_health_search_fetch_and_errors(
    tmp_path, auth_secret, fake_adapter, monkeypatch, capsys
):
    del auth_secret
    for k in [k for k in os.environ if k.startswith("POLYWEB_") and k != "POLYWEB_AUTH_JWT_SECRET"]:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("POLYWEB_ENCRYPTION_KEY_FILE", str(tmp_path / "master.key"))
    get_settings.cache_clear()
    repo = await SQLiteRepository.open(tmp_path / "cli-int.db")
    try:
        app = create_app([fake_adapter], repository=repo)
        async with app.router.lifespan_context(app):
            pkey = await issue_project_key(repo, prefix="cli-int")
            args = (repo, pkey.project_id, pkey.owner.id, [fake_adapter], monkeypatch)
            await bind_existing_project(*args, app.state.secret_store)
            tx, store = httpx.ASGITransport(app=app), creds.FileCredentialStore(tmp_path / "cfg")

            async def go(cmd, t=None):
                rc = await _run(shlex.split(cmd), store=store, transport=t)
                return rc, *capsys.readouterr()

            assert (await go("config set --api-url http://127.0.0.1:8201 --json"))[0] == 0
            monkeypatch.setattr(sys, "stdin", io.StringIO(f"{pkey.raw}\n"))
            rc, out, err = await go("config set-api-key --api-key-stdin --json")
            assert rc == 0 and pkey.raw not in out + err
            rc, out, _ = await go("health --json", tx)
            assert rc == 0 and json.loads(out) == {"status": "ok"}
            rc, out, _ = await go("health --ready --json", tx)
            assert rc == 0 and json.loads(out)["status"] == "ready"
            rc, out, err = await go("search asyncio --deadline-ms 5000 --json", tx)
            sd = json.loads(out)
            assert rc == 0 and sd["provider"] == "fake" and sd["results"][0]["title"] == "Example"
            assert pkey.raw not in out + err
            rc, out, err = await go("fetch https://example.com/doc --raw", tx)
            assert rc == 0 and out == "Fetched example content." and pkey.raw not in out + err
            bad_key = "fs_live_invalid_key_do_not_leak_999"
            monkeypatch.setenv(creds.ENV_API_KEY, bad_key)
            rc, out, err = await go("fetch https://example.com/p --json", tx)
            assert rc == _io.ExitCode.AUTH and json.loads(err)["status_code"] == 401
            assert bad_key not in out + err
            email = temp_email("cli-422")
            await create_temp_user(repo, email)
            jwt = (await login_service(app.state.auth_service, email)).get_secret_value()
            monkeypatch.delenv(creds.ENV_API_KEY)
            monkeypatch.setenv(creds.ENV_ADMIN_TOKEN, jwt)
            assert (await go("config clear-api-key --json"))[0] == 0
            rc, out, err = await go("fetch https://example.com/p --json", tx)
            assert rc == _io.ExitCode.USAGE and json.loads(err)["status_code"] == 422
            assert jwt not in out + err
    finally:
        await repo.close()
