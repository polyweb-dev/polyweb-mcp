"""Unit tests for polyweb-admin vault, pools, and project bindings/routing CLI."""

import io
import json
import os
import shlex
import sys
from uuid import uuid4

import httpx
from pydantic import SecretStr

from polyweb.cli import _io
from polyweb.cli.admin import _run
from polyweb.infrastructure import client_credentials as creds
from polyweb.models.client import ProfileConfig, StoredSession

_NOW, _R, _JWT = "2026-12-12T12:00:00Z", httpx.Response, "eyJadm.eyJpld.ok"


async def test_admin_vault_pools_and_bindings_cli(tmp_path, monkeypatch, capsys):
    for k in [k for k in os.environ if k.startswith("POLYWEB_")]:
        monkeypatch.delenv(k, raising=False)
    kid, lid, pid, uid = (str(uuid4()) for _ in range(4))
    s1, s2, s3 = "sk-exa-raw-111", "sk-exa-raw-222", "sk-exa-rot-333"
    seen, st, op = [], {"empty": True, "del": [{"id": lid, "project_id": pid}]}, ["search"]
    rt, bdg = dict(limit=5, window_seconds=60), dict(limit=10.5, period="month")
    k1 = dict(id=kid, provider_type="exa", label="k1", auth_mode="api_key", status="active")
    k1 |= dict(generation=1, created_at=_NOW, capacity={"limit": 10, "window_seconds": 60})
    k1 |= dict(overcommit=True, contention_mode="equal", pool_count=1, health="ok")
    k2 = k1 | dict(label="k-plain", capacity=None, health=None)
    dev = dict(user_code="ABCD-1234", verification_uri="https://oa.test", interval=5)
    dev["expires_in"] = 600
    ost_p = dict(credential_id=kid, status="pending", interval=5)
    ost_c = dict(credential_id=kid, status="connected", scopes="search", connected_at=_NOW)
    vps = [dict(id=pid, name="Alpha", available_providers=["exa"])]
    vps.append(dict(id=str(uuid4()), name="Beta", available_providers=[]))
    pool = dict(id=lid, credential_id=kid, project_id=pid, provider_type="exa", label="p1", rate=rt)
    pool |= dict(budget=bdg, budget_used_usd=1.25, operations=op, operation_limits={"search": 5})
    pp = dict(pool_id=lid, label="p1", provider_type="exa", key_label="k1", owner={"user_id": uid})
    pp |= dict(rate={"limit": None, "window_seconds": 60}, budget=None, budget_used=0)
    pp |= dict(operations=op, operation_limits=None, overcommit=True)
    pvb = dict(capability=op, credentials=[], bindings=[])
    pvs = dict(project_id=pid, allocations=[], providers=[])
    for n, ks, av, en, ef in (("exa", 0, 1, 1, op), ("you", 0, 1, 0, []), ("tavily", 1, 0, 0, [])):
        d = pvb | dict(provider_type=n, kill_switch=bool(ks), available=bool(av), enabled=bool(en))
        pvs["providers"].append(d | dict(system_enabled_operations=ef, effective_operations=ef))
    bnd = dict(id=lid, project_id=pid, credential_id=kid, route_label="exa", enabled_operations=op)
    bnd |= dict(priority=1, overrides={}, version=1)
    crd = dict(id=kid, provider_type="exa", owner_scope="system", label="k1", auth_mode="api_key")
    crd |= dict(status="active", permitted_operations=op, can_manage=False, generation=None)
    ex = dict(provider="exa", name="Exa", call_cost_usd="0.005")
    s_o = dict(strategy="free_first", providers=[ex], not_allowed=["tavily"])
    ro = dict(revision=2, search=s_o, fetch=dict(strategy="lowest_cost", providers=[]))
    vk, vp = f"/api/v1/account/vault/keys/{kid}", f"/api/v1/account/vault/pools/{lid}"
    pm, kv = f"/api/v1/projects/{pid}", "/api/v1/account/vault/keys"

    def handler(req: httpx.Request) -> httpx.Response:
        b, p, m = json.loads(req.content) if req.content else None, req.url.path, req.method
        ep = st["empty"]
        seen.append((m, p, req.headers.get("authorization"), b))
        r: dict[tuple[str, str], tuple[int, object]] = {
            ("POST", kv): (201, k1),
            ("POST", f"{vk}/pools"): (201, pool),
            ("PATCH", vk): (200, k1 | {"label": (b or {}).get("label", "k1")}),
            ("DELETE", vk): (200, {"deleted_pools": st["del"]}),
            ("POST", f"{vk}/rotate"): (200, k1 | {"generation": 2}),
            ("POST", f"{vk}/oauth/device"): (200, dev),
            ("POST", f"{vk}/oauth/poll"): (200, ost_p),
            ("GET", f"{vk}/oauth"): (200, ost_c),
            ("POST", f"{vp}/unassign"): (200, pool | {"project_id": None}),
            ("GET", f"{pm}/providers"): (200, pvs | ({"providers": []} if ep else {})),
        }
        g1 = ((kv, [k1, k2]), ("/api/v1/account/vault/projects", vps), (f"{vk}/pools", [pool]))
        for k, v in (*g1, (f"{pm}/pools", [pp]), (f"{pm}/bindings", [bnd])):
            r[("GET", k)] = (200, [] if ep else v)
        r[("GET", f"{pm}/credentials")] = (200, [] if ep else [crd])
        r[("DELETE", f"{vk}/oauth")] = r[("DELETE", vp)] = (204, None)
        for k in (("GET", vp), ("PATCH", vp), ("POST", f"{vp}/assign"), ("POST", f"{vp}/copy")):
            r[k] = (200, pool)
        r[("GET", f"{pm}/routing/order")] = r[("PUT", f"{pm}/routing/order/search")] = (200, ro)
        c, bd = r[(m, p)]
        return _R(c) if bd is None else _R(c, json=bd)

    store = creds.FileCredentialStore(tmp_path / "cfg")
    store.upsert_profile(ProfileConfig(name="default", api_url="https://api.test"), activate=True)
    ss = StoredSession(access_token=SecretStr(_JWT), refresh_token=SecretStr("r1"))
    store.save_session("default", ss.model_copy(update={"api_key": SecretStr("fs_live_no")}))
    tx = httpx.MockTransport(handler)

    async def go(args, text=""):
        monkeypatch.setattr(sys, "stdin", io.StringIO(text))
        av = shlex.split(args) if isinstance(args, str) else list(args)
        return await _run(av, store=store, transport=tx), *capsys.readouterr()

    kc, pc = "vault keys create --provider exa --label k", f"pools create {kid} --label p"
    rs, ku, pu = f"bindings routing-set {pid}", f"vault keys update {kid}", f"pools update {lid}"
    rk = f"vault keys rotate {kid} --expected-generation"
    for bad in (f"{kc} --secret r1", f"{rk} 1 --api-key r2"):
        rc, out, err = await go(bad)
        assert rc == _io.ExitCode.USAGE and "r1" not in out + err and "r2" not in out + err
    monkeypatch.setenv("EXA_SEC", s2)
    rss = f"{rs} search --strategy"
    errs = f"{kc} --secret-stdin --secret-env EXA_SEC|{kc} --secret-env NO|{kc} --secret-env ' '"
    errs += f"|{kc}|{kc} --auth-mode oauth --secret-stdin|{kc} --auth-mode keyless"
    errs += f" --secret-env EXA_SEC|vault keys update ../bad --label x|{ku}|{rk} 0 -y"
    errs += f"|{ku} --clear-capacity --capacity-limit 5|{ku} --overcommit --no-overcommit"
    errs += f"|{pc} --budget-period day|{pc} --budget-json '{{}}' --budget-limit 5|{pu}"
    errs += f"|{pc} --budget-json '[1]'|{pc} --project bad-uuid"
    errs += f"|{pu} --clear-budget --budget-limit 5|{rs} crawl --strategy free_first"
    errs += f"|{pu} --clear-operation-limits --operation-limits-json '{{}}'"
    errs += f"|{rss} free_first --order exa|{rss} custom --order ''|{rss} custom --order a,,b"
    errs += f"|{rss} custom --order a,a|{rss} custom --order ../x"
    for cmd in errs.split("|"):
        assert (await go(cmd))[0] == _io.ExitCode.USAGE
    gs = f"vault keys rotate {kid} --expected-generation 1 --secret-stdin|vault keys delete {kid}"
    gs += f"|vault oauth disconnect {kid}|pools delete {lid}|pools unassign {lid}"
    for g in gs.split("|"):
        rc, _, err = await go(f"{g} --json", f"{s3}\n")
        assert rc == _io.ExitCode.USAGE and json.loads(err)["code"] == "confirmation_required"
    em = f"vault keys list=no vault keys|vault projects=no vault projects|pools list {kid}=no pools"
    em += f"|bindings pools {pid}=no project pools|bindings providers {pid}=no providers"
    em += f"|bindings list {pid}=no bindings|bindings credentials {pid}=no credentials"
    for pair in em.split("|"):
        c, want = pair.split("=", 1)
        assert want in (await go(f"{c} --output text"))[1]
    st["empty"] = False
    cr = f"{kc} --secret-stdin --capacity-limit 0 --capacity-window 30 --no-overcommit"
    rc, out, err = await go(f"{cr} --contention-mode ratio --output text", f"  {s1}\n")
    w = dict(provider_type="exa", label="k", auth_mode="api_key", secret=s1, overcommit=False)
    w |= dict(capacity={"limit": 0, "window_seconds": 30}, contention_mode="ratio")
    assert rc == 0 and "created vault key" in out and s1 not in out + err and seen[-1][3] == w
    rc, out, err = await go(f"{kc} --secret-env EXA_SEC --json")
    assert rc == 0 and seen[-1][3]["secret"] == s2 and s2 not in out + err
    for mode, prov in (("oauth", "parallel"), ("keyless", "duckduckgo")):
        rc, _, _ = await go(
            f"vault keys create --provider {prov} --label {mode} --auth-mode {mode}"
        )
        assert rc == 0 and seen[-1][3]["auth_mode"] == mode and seen[-1][3]["secret"] is None
    rot = f"vault keys rotate {kid} --expected-generation 1 --secret-stdin -y --output text"
    rc, out, err = await go(rot, f"{s3}\n")
    assert rc == 0 and "gen=2" in out and s3 not in out + err
    assert seen[-1][3] == {"expected_generation": 1, "secret": s3}
    c1 = f"{pc} --project {pid} --rate-limit 5 --rate-window 60 --budget-limit 10.50"
    c1 += " --budget-period week --operation search --operation-limits-json '{\"search\":5}'"
    rc, out, _ = await go(f"{c1} --output text")
    assert rc == 0 and "created pool" in out
    assert seen[-1][3]["budget"] == {"limit": 10.5, "period": "week"}
    (bf := tmp_path / "b.json").write_text('{"limit": 20, "period": "day"}', encoding="utf-8")
    assert (await go(["pools", "create", kid, "--label", "p2", "--budget-json", f"@{bf}"]))[0] == 0
    assert seen[-1][3]["budget"] == {"limit": 20.0, "period": "day"}
    w3 = {"capacity": {"limit": None, "window_seconds": 45}, "overcommit": True}
    w3["contention_mode"] = "ratio"
    c_clr, c_cp = f"{pu} --clear-budget --clear-operation-limits --json", f"pools copy {lid}"
    c_ord = f"{rs} search --strategy custom --order exa,tavily --output text"
    u2 = f"{pu} --rate-limit 20 --operation fetch --operation-limits-json '{{\"fetch\":3}}'"
    for cmd, wb in (
        (f"{ku} --label k2 --output text", {"label": "k2"}),
        (f"{ku} --clear-capacity --json", {"capacity": None}),
        (f"{ku} --capacity-window 45 --overcommit --contention-mode ratio --json", w3),
        (f"{pu} --label p3 --json", {"label": "p3"}),
        (c_clr, {"budget": None, "operation_limits": None}),
        (f"pools assign {lid} --project {pid} --output text", {"project_id": pid}),
        (f"{c_cp} --project {pid} --json", {"project_id": pid}),
        (f"{c_cp} --project {pid} --label cp --output text", {"project_id": pid, "label": "cp"}),
        (f"{rs} search --strategy free_first --json", {"strategy": "free_first"}),
        (c_ord, {"strategy": "custom", "order": ["exa", "tavily"]}),
    ):
        assert (await go(cmd))[0] == 0 and seen[-1][3] == wb
    assert (await go(f"{u2} --output text"))[0] == 0
    assert seen[-1][3]["operation_limits"] == {"fetch": 3}
    assert json.loads((await go(f"vault oauth disconnect {kid} -y --json"))[1])["disconnected"]
    assert json.loads((await go(f"pools delete {lid} -y --json"))[1])["deleted"]
    assert f"deleted_pools=1: {lid}" in (await go(f"vault keys delete {kid} -y --output text"))[1]
    st["del"] = []
    txs = f"vault keys list=cap=10/60s|vault keys delete {kid} -y=deleted_pools=0)"
    txs += f"|vault oauth start {kid}=https://oa.test|vault oauth poll {kid}=interval: 5s"
    txs += f"|vault oauth status {kid}=scopes: search|vault projects=available=(none)"
    txs += f"|pools list {kid}=budget=$10.5/month used=$1.25|pools get {lid}=operation_limits:"
    txs += f"|pools unassign {lid} -y=unassigned pool|bindings pools {pid}=unlimited/60s"
    txs += f"|bindings providers {pid}=exa  enabled|bindings providers {pid}=you  available"
    txs += f"|bindings providers {pid}=[kill-switch]|bindings list {pid}=priority=1"
    txs += f"|bindings credentials {pid}=system  api_key|bindings routing-get {pid}=not_allowed="
    txs += f"|bindings routing-get {pid}=providers=(none)|vault keys list=k-plain"
    for pair in txs.split("|"):
        c, want = pair.split("=", 1)
        rc, out, _ = await go(f"{c} --output text")
        assert rc == 0 and want in out
    assert all(req[2] == f"Bearer {_JWT}" for req in seen)
