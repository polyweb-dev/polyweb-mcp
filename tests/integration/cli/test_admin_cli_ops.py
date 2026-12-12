"""End-to-end integration tests for polyweb-admin providers, limits, settings, and ops CLI."""

import io
import json
import os
import shlex
import sys
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from decimal import Decimal as D
from uuid import UUID, uuid4

import httpx

from polyweb.cli import _io
from polyweb.cli.admin import _run
from polyweb.configuration.config import get_settings
from polyweb.configuration.provider_config import get_provider_configs
from polyweb.infrastructure import client_credentials as creds
from polyweb.models.contracts import UsageEvent, UsageOperation
from polyweb.models.observability import ActorType, ExecutionAttribution
from polyweb.persistence.storage import SQLiteRepository
from polyweb.routers.api import create_app
from tests.fixtures.auth import create_temp_user, temp_email


async def test_admin_cli_providers_and_ops_e2e(tmp_path, auth_secret, monkeypatch, capsys):
    del auth_secret
    monkeypatch.chdir(tmp_path)
    keep = {"POLYWEB_AUTH_JWT_SECRET", "POLYWEB_PROVIDER_MOCK_URL"}
    for k in [k for k in os.environ if k.startswith("POLYWEB_") and k not in keep]:
        monkeypatch.delenv(k, raising=False)
    ev0 = {"POLYWEB_UPDATER_URL": "", "POLYWEB_UPDATER_HMAC_SECRET": ""}
    ev0 |= {"POLYWEB_ENCRYPTION_KEY": "ops-k", "POLYWEB_ENCRYPTION_KEY_FILE": f"{tmp_path}/m"}
    for k, v in ev0.items():
        monkeypatch.setenv(k, v)
    get_settings.cache_clear()
    get_provider_configs.cache_clear()
    async with AsyncExitStack() as st:
        st.callback(get_settings.cache_clear)
        st.callback(get_provider_configs.cache_clear)
        repo = await SQLiteRepository.open(tmp_path / "admin-ops.db")
        st.push_async_callback(repo.close)
        app = create_app([], repository=repo)
        await st.enter_async_context(app.router.lifespan_context(app))
        tx, store = httpx.ASGITransport(app=app), creds.FileCredentialStore(tmp_path / "cfg")
        pw, url, secs, logs = "Ops Pass123!", "http://127.0.0.1:8201", {"Ops Pass123!"}, []
        adm = await create_temp_user(repo, temp_email("oadm"), system_admin=True, password=pw)
        mem = await create_temp_user(repo, temp_email("omem"), system_admin=False, password=pw)

        async def go(args, *, prof="adm", text="", check=True):
            monkeypatch.setattr(sys, "stdin", io.StringIO(text))
            av = [*shlex.split(args), "--profile", prof, "--json"]
            rc = await _run(av, store=store, transport=tx)
            out, err = capsys.readouterr()
            logs.append(out + err)
            if not check:
                return rc, out, err
            assert rc == 0
            return json.loads(out)

        def keyed(lim):
            return next(a for a in lim["auths"] if a["auth_mode"] == "keyed")

        for prof, u in (("adm", adm), ("mem", mem)):
            la = f"auth login --email {u.email} --api-url {url} --password-stdin"
            assert (await go(la, prof=prof, text=f"{pw}\n"))["authenticated"]
            s = store.load_session(prof)
            assert s and s.access_token and s.refresh_token
            secs.update((s.access_token.get_secret_value(), s.refresh_token.get_secret_value()))
        j, P, M, L, S, U = json.dumps, "providers", "manual-quota", "limits", "settings", "usage"
        den = f"{P} list|routing get|{S} system-get|{L} get exa|{U} system-stats"
        for cmd in f"{den}|system update-plan".split("|"):
            assert (await go(cmd, prof="mem", check=False))[0] == _io.ExitCode.AUTH
        assert (await go("system version", prof="mem"))["version"]
        p1, p2 = [(await go(f"projects create {n}"))["id"] for n in ("One", "Two")]
        assert len(await go(f"{P} prices")) >= 8 and len(await go(f"{P} list")) >= 8
        u = [(await go(f"{P} update exa --{f}"))["enabled"] for f in ("disabled", "enabled")]
        assert u == [False, True] and (await go(f"{P} get exa"))["provider_id"] == "exa"
        assert (await go(f"{P} reset-breaker exa -y"))["state"] == "closed"
        r5, mg = (await go("routing set --max-attempts 5"))["max_attempts"], f"{M} get brave"
        assert r5 == (await go("routing get"))["max_attempts"] == 5 and await go(mg) is None
        mqs = f"{M} set brave --billing-start 2026-12-01 --billing-end 2027-01-01"
        mr = (await go(f"{mqs} --allowance 50 --current-usage 10"))["remaining"]
        assert D(mr) == D(40) and D((await go(mg))["allowance"]) == D(50)
        assert (await go(f"{M} delete brave -y"))["deleted"] and await go(mg) is None
        lb = j(dict(version=keyed(await go(f"{L} get exa"))["search"]["version"], plan_name="Pro"))
        k1 = keyed(await go(f"{L} update exa keyed search --body '{lb}'"))
        k2 = keyed(await go(f'{L} set-budget exa keyed --body \'{{"search_usd":"10"}}\''))
        assert k1["search"]["plan_name"] == "Pro" and D(k2["grants"]["search_granted_usd"]) == D(10)
        ev_l = (await go(f"{L} history exa --auth-mode keyed --limit 10"))["events"]
        sy, ky = (await go(f"{L} sync exa"))["status"], await go(f"{L} keys exa")
        assert any(e["reason"] == "grant" for e in ev_l) and sy == "skipped" and ky == []
        sr, ra = (await go(f"{S} system-get"))["revision"], '"routing":{"max_attempts":'
        s1 = await go(f"{S} system-set --body '{{\"expected_revision\":{sr},{ra}6}}}}'")
        ps1 = await go(f"{S} project-set {p1} --body '{{\"expected_revision\":0,{ra}4}}}}'")
        cp = dict(source_project_id=p1, expected_source_revision=ps1["project_revision"])
        cp |= dict(expected_target_revision=(await go(f"{S} project-get {p2}"))["project_revision"])
        cp_b = j(cp | dict(expected_system_revision=s1["revision"]))
        cr = [await go(f"{S} {s} {p2} --body '{cp_b}'") for s in ("copy-preview", "copy-apply -y")]
        assert all(r["target"]["effective_settings"]["routing.max_attempts"] == 4 for r in cr)
        at = ExecutionAttribution(project_id=UUID(p1), actor_type=ActorType.HUMAN, actor_id=adm.id)
        ev_d = dict(provider="exa", operation=UsageOperation.SEARCH, units=D(1))
        await repo.record_usage(UsageEvent(**ev_d, observed_at=datetime.now(UTC)), attribution=at)
        u_q = ((f"{U} project {p1}", "totals"), (f"{U} project-dashboard {p1}", "totals"))
        for c, k in (*u_q, (f"{U} system-stats", "usage_totals")):
            assert (await go(c))[k][0]["provider"] == "exa"
        sd, tl = await go(f"{U} system-dashboard"), await go(f"traces list {p1}")
        rr = (await go(f"retention run {p1} --data-class traces -y"))["deleted_rows"]
        assert len(sd["provider_limits"]) >= 8 and tl["items"] == [] and rr == 0
        v, up = await go("system version"), await go("system update-plan --channel stable")
        assert not up["updater_configured"] and up["installed"]["version"] == v["version"]
        es = f"{P} test exa=5|{L} sync-key exa {uuid4()}=4|traces get {p1} {'a' * 32}=4"
        es += f"|system update-start --target-version 1.2.3 -y=5|{P} reset-breaker exa=2"
        for pair in es.split("|"):
            assert (await go(pair.split("=")[0], check=False))[0] == int(pair.split("=")[1])
        assert all(sec not in "\n".join(logs) for sec in secs)
