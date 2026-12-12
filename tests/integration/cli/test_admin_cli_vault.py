"""End-to-end integration tests for polyweb-admin vault, pools, and routing CLI."""

import io
import json
import os
import shlex
import sys
from uuid import UUID

import httpx

from polyweb.cli import _io
from polyweb.cli.admin import _run
from polyweb.configuration.config import get_settings
from polyweb.infrastructure import client_credentials as creds
from polyweb.persistence.storage import SQLiteRepository
from polyweb.routers.api import create_app
from polyweb.services.credentials import credential_secret_slot as _slot
from tests.fixtures.auth import create_temp_user, temp_email


async def test_admin_cli_vault_pools_routing_e2e(tmp_path, auth_secret, monkeypatch, capsys):
    del auth_secret
    keep = {"POLYWEB_AUTH_JWT_SECRET", "POLYWEB_PROVIDER_MOCK_URL"}
    for k in [k for k in os.environ if k.startswith("POLYWEB_") and k not in keep]:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("POLYWEB_ENCRYPTION_KEY", "admin-cli-vault-int-key")
    monkeypatch.setenv("POLYWEB_ENCRYPTION_KEY_FILE", str(tmp_path / "master.key"))
    get_settings.cache_clear()
    repo = await SQLiteRepository.open(tmp_path / "admin-vault.db")
    try:
        app = create_app([], repository=repo)
        async with app.router.lifespan_context(app):
            tx, store = httpx.ASGITransport(app=app), creds.FileCredentialStore(tmp_path / "cfg")
            pw, s1, s2 = "Vault Pass123!", "sk-exa-e2e-initial-sec", "sk-exa-e2e-rotated-sec"
            adm = await create_temp_user(repo, temp_email("vadm"), system_admin=True, password=pw)
            secs, logs, ss = {pw, s1, s2}, [], app.state.secret_store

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

            la = f"auth login --email {adm.email} --api-url http://127.0.0.1:8201 --password-stdin"
            assert (await go(la, f"{pw}\n"))["authenticated"]
            s = store.load_session("default")
            assert s and s.access_token and s.refresh_token
            secs.update((s.access_token.get_secret_value(), s.refresh_token.get_secret_value()))
            p1, p2 = [(await go(f"projects create {n}"))["id"] for n in ("Alpha", "Beta")]
            cr = "vault keys create --provider exa --label e1 --secret-stdin --capacity-limit 10"
            kid = (await go(cr, f"{s1}\n"))["id"]
            assert await ss.get(_slot(UUID(kid), 1)) == s1
            assert [k["id"] for k in await go("vault keys list")] == [kid]
            ku = f"vault keys update {kid}"
            assert (await go(f"{ku} --capacity-limit 5", check=False))[0] == _io.ExitCode.USAGE
            vk = await go(f"{ku} --label e2 --no-overcommit --contention-mode ratio")
            assert (vk["label"], vk["overcommit"], vk["contention_mode"]) == ("e2", False, "ratio")
            assert vk["capacity"]["limit"] == 10
            vk = await go(f"{ku} --capacity-limit unlimited --capacity-window 30")
            assert vk["capacity"] == {"window_seconds": 30}
            assert not (await go(f"{ku} --clear-capacity")).get("capacity")
            rot0 = f"vault keys rotate {kid} --expected-generation 1 --secret-stdin"
            rc, _, err = await go(rot0, "", False)
            assert rc == _io.ExitCode.USAGE and json.loads(err)["code"] == "confirmation_required"
            monkeypatch.setenv("EXA_ROT_SEC", s2)
            rot1 = f"vault keys rotate {kid} --expected-generation 1 --secret-env EXA_ROT_SEC -y"
            assert (await go(rot1))["generation"] == 2 and await ss.get(_slot(UUID(kid), 2)) == s2
            ok = await go("vault keys create --provider parallel --label o --auth-mode oauth")
            oid = ok["id"]
            assert (await go(f"vault oauth status {oid}"))["status"] == "disconnected"
            assert (await go(f"vault oauth disconnect {oid} -y"))["disconnected"]
            assert not (await go(f"vault keys delete {oid} -y"))["deleted_pools"]
            assert {vp["id"] for vp in await go("vault projects")} == {p1, p2}
            pc = f"pools create {kid} --label p1 --budget-limit 12.50 --budget-period week"
            lid = (await go(pc))["id"]
            pl_ls, pl_g = await go(f"pools list {kid}"), await go(f"pools get {lid}")
            assert ([p["id"] for p in pl_ls], pl_g["budget"]["period"]) == ([lid], "week")
            assert (await go(f"pools update {lid} --rate-limit 5", check=False))[0] == 2
            assert (await go(f"pools update {lid} --budget-limit 25", check=False))[0] == 2
            pl = await go(f"pools update {lid} --label p2 --rate-limit 20 --rate-window 30")
            assert (pl["label"], pl["budget"]["limit"]) == ("p2", 12.5)
            assert pl["rate"] == {"limit": 20, "window_seconds": 30}
            pl = await go(f"pools update {lid} --budget-limit 25 --budget-period day")
            assert pl["budget"] == {"limit": 25.0, "period": "day"}
            pl = await go(f"pools update {lid} --rate-limit unlimited --rate-window 45")
            assert pl["rate"] == {"window_seconds": 45}
            assert not (await go(f"pools update {lid} --clear-budget")).get("budget")
            assert (await go(f"pools assign {lid} --project {p1}"))["project_id"] == p1
            assert not (await go(f"pools unassign {lid} -y")).get("project_id")
            assert (await go(f"pools assign {lid} --project {p1}"))["project_id"] == p1
            cp = await go(f"pools copy {lid} --project {p2} --label p2c")
            assert (cp["project_id"], cp["label"]) == (p2, "p2c")
            pp, pv = await go(f"bindings pools {p1}"), await go(f"bindings providers {p1}")
            bl, cl = await go(f"bindings list {p1}"), await go(f"bindings credentials {p1}")
            assert ([x["pool_id"] for x in pp], pv["project_id"]) == ([lid], p1)
            assert ([b["credential_id"] for b in bl], [c["id"] for c in cl]) == ([kid], [kid])
            rg = await go(f"bindings routing-get {p1}")
            r1 = await go(f"bindings routing-set {p1} search --strategy free_first")
            r2 = await go(f"bindings routing-set {p1} search --strategy custom --order exa")
            assert [i["provider"] for i in rg["search"]["providers"]] == ["exa"]
            assert (r1["search"]["strategy"], r2["search"]["strategy"]) == ("free_first", "custom")
            gs = f"pools unassign {lid}|pools delete {cp['id']}|vault keys delete {kid}"
            for g in gs.split("|"):
                assert (await go(g, check=False))[0] == _io.ExitCode.USAGE
            assert (await go(f"pools delete {cp['id']} -y"))["deleted"]
            dk = await go(f"vault keys delete {kid} -y")
            assert [d["id"] for d in dk["deleted_pools"]] == [lid]
            assert all(sec not in "\n".join(logs) for sec in secs)
    finally:
        await repo.close()
        get_settings.cache_clear()
