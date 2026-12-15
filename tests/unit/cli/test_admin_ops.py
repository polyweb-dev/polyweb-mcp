"""Unit tests for polyweb-admin providers, routing, limits, settings, ops, and system CLI."""

import io
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import httpx
from pydantic import SecretStr as SStr

import polyweb
from polyweb.cli import _io
from polyweb.cli.admin import _run
from polyweb.infrastructure import client_credentials as creds
from polyweb.models.client import ProfileConfig, StoredSession
from polyweb.services.admin_client import AdminApiClient
from polyweb.services.api_client import PolywebApiClient

_T, _R, _JWT = "2026-12-12T12:00:00Z", httpx.Response, "eyJadm.eyJpld.ok"
_FX = """{"$V/providers":[{"provider_id":"exa","enabled":true,"enable_mask":7,"support_mask":7,
"health":"healthy","circuit_breaker":{"state":"closed","updated_at":"$T"},"latency_p95_ms":42,
"secret_presence":"configured","reset_schedule":"monthly","tavily_key_environment":"prod"}],
"$V/provider-prices":[{"provider_id":"exa","call_cost_usd":{"search":"0.005"},
"keyless_call_cost_usd":{"fetch":"0"},"free":false,"keyless":true},{"provider_id":"you",
"call_cost_usd":{},"keyless_call_cost_usd":{},"free":true,"keyless":true}],"$E/test":{$X,"ok":true,
"status":"healthy","latency_ms":12,"detail":"ok-probe","checked_at":"$T"},"$E/manual-quota":{$X,
"billing_start":"2026-12-01","billing_end":"2027-01-01","allowance":"50","current_usage":"10",
"note":"ops","remaining":"40","remaining_percent":"80","updated_at":"$T"},"$E/limits":{$X,
"active_auth_mode":"keyed","generated_at":"$T","auths":[{$AM,"transport_available":true,"grants":{
$X,$AM,"search_granted_usd":"10"},"usd_views":[{"state":"finite","operation":"search",
"remaining_usd":"9"}]},{"auth_mode":"keyless"}]},"$E/limits/history":{"next_cursor":"cur-h",
"events":[{$X,"event_id":"e1",$AM,"operation":"search","observed_at":"$T","source":"local",
"reason":"grant"},{$X,"event_id":"e2",$AM,"observed_at":"$T","source":"local","reason":"grant"}]},
"$E/limits/keys":[{"key_id":"$K","label":"k1","auth_mode":"api_key","oauth_connected":true,
"balance":{$X,"pool_id":"p",$AM,"native_unit":"USD","remaining":"5","allowance":"10"}},{"key_id":
"$L","label":"k2","auth_mode":"keyless"}],"syn":{$X,"status":"synced","observed_at":"$T","changed":
true,"reason":"cadence","error_code":"warn"},"$V/routing/config":{"fallback_policy":"chained",
"max_attempts":3},"$V/system/settings":{"revision":1},"$PM/settings":{"namespace":"projects",
"project_id":"$P1","system_revision":1,"project_revision":2,"effective_settings":{
"execution.cache_enabled":false,"routing.max_attempts":4,"trace.detail":"full",
"trace.retention_days":null},"provenance_by_field":{"routing.max_attempts":
"project_override"}},"$PM/settings/copy/preview":{"source_project_id":"$P2","target_project_id":
"$P1","mode":"overrides_only","fields":[],"source_revision":1,"target_revision":2,
"system_revision":1,"overrides":{},"effective_snapshot":{},"rejected":[],"bindings":[]},
"$PM/traces":{"next_cursor":"cur-t","generated_at":"$T","items":[{"trace_id":"$TID","operation":
"search","started_at":"$T","duration_ms":9,$X,"outcome":"error","error":{"type":"Err","message":
"boom"}}]},"sp":{"span_id":"s1","name":"n","stage":"Route","kind":"internal","started_at":"$T",
"ended_at":"$T","duration_ms":4,"outcome":"success"},"$PM/usage":{"project_id":"$P1",
"generated_at":"$T","totals":[{$X,"operation":"search","total_units":"2","event_count":2,"cost_usd":
"0.05"},{"provider":"you","operation":"fetch","total_units":"1","event_count":1}]},"/stats":{
"notice":"ok","recent_usage":[],"latest_quota":[],"latest_health":[],"usage_totals":[{$X,
"operation":"search","total_units":"2","event_count":2}]},"$PM/retention/runs":{"id":"$A",
"project_id":"$P1","data_class":"traces","cutoff":"$T","status":"completed","started_at":"$T",
"deleted_rows":3,"error_code":"partial"},"$V/system/version":{$S0,"git_sha":"1234567","built_at":
"$T","alembic_head":"rev1","docs_url":"https://d.test","release_notes_url":"https://d.test"},
"$V/system/updates/plan":{"channel":"beta","updater_configured":true,"available_version":"1.2.3",
"status_message":"ready","plan":{"installed":{$S0,"backend_digest":"b","ui_digest":"u",
"alembic_revision":"r"},$B,"steps":[],"total_estimated_downtime_seconds":30},"active_job":{"job_id":
"j0","idempotency_key":"ik0","requested_by":"adm",$B,"status":"pending","created_at":"$T",
"updated_at":"$T","last_verified_version":"1.0.0","last_verified_backend_image":"b",
"last_verified_ui_image":"u","last_verified_schema":"r"}},"$V/system/updates":{"job_id":"j1",
"status":"pending","progress_token":"pt-sec-999","progress_url":"/p","target_version":"1.2.3",
"steps":[]},"$E/circuit-breaker/reset":{$X,"state":"closed","updated_at":"$T"}}"""


async def test_admin_providers_and_ops_cli(tmp_path, monkeypatch, capsys):
    for k in [k for k in os.environ if k.startswith("POLYWEB_")]:
        monkeypatch.delenv(k, raising=False)
    D, j, jl = dict, json.dumps, json.loads
    pid, p2, kid, lid, aid = (str(uuid4()) for _ in range(5))
    tid, seen, st, raw = "0123456789abcdef" * 2, [], {"empty": True}, _FX
    v, ex, pm = "/api/v1", "/api/v1/providers/exa", f"/api/v1/projects/{pid}"
    L, S, V = f"{ex}/limits", f"{pm}/settings", f"{v}/system"
    r1 = {"$X": '"provider":"exa"', "$AM": '"auth_mode":"keyed"', "$E": ex, "$PM": pm, "$V": v}
    r2 = {"$S0": '"version":"1.0.0","channel":"stable"', "$T": _T, "$P1": pid, "$P2": p2}
    r3 = {"$B": '"channel":"beta","target_version":"1.2.3"', "$K": kid, "$L": lid, "$A": aid}
    for tok, val in (r1 | r2 | r3 | {"$TID": tid}).items():
        raw = raw.replace(tok, val)
    f = jl(raw)
    f[ex], f[f"{pm}/dashboard"] = f[f"{v}/providers"][0], f[f"{pm}/usage"]
    f[f"{v}/providers"].append(f[ex] | D(provider_id="you", enabled=False, health=None))
    f[f"{V}/settings"]["routing"], f[f"{S}/copy/preview"]["target"] = f[f"{v}/routing/config"], f[S]
    f[f"{S}/copy"] = f[f"{S}/copy/preview"] | D(bindings_copied=[kid], audit_event_id=aid)
    f[f"{pm}/traces/{tid}"] = f[f"{pm}/traces"]["items"][0] | D(input="hi", spans=[f["sp"]])
    f[f"{V}/updates/plan"]["installed"] = f[f"{V}/version"]
    f["/dashboard"] = f["/stats"] | D(generated_at=_T, provider_limits=[f[L]])
    b0, n_r, n_a = f[f"{L}/keys"][0]["balance"], {"remaining": None}, {"allowance": None}
    for i, ov in enumerate((n_r | n_a, n_a, n_r), 3):
        f[f"{L}/keys"].append(D(key_id=aid, label=f"k{i}", balance=b0 | ov))
    em_r = {f"{L}/history": {"events": []}, f"{pm}/traces": {"items": [], "generated_at": _T}}
    em_r[f"{pm}/usage"] = f[f"{pm}/usage"] | {"totals": []}

    def handler(req: httpx.Request) -> httpx.Response:
        b = jl(req.content) if req.content else None
        q, p, m, ep = req.url.query.decode(), req.url.path, req.method, st["empty"]
        seen.append((m, p, req.headers.get("authorization"), q, b))
        if p == f"{ex}/manual-quota" and m in {"GET", "DELETE"}:
            if m == "DELETE":
                return _R(204)
            if ep:
                return _R(200, content=b"null", headers={"content-type": "application/json"})
            sc = {"credential_id": kid} if "credential_id=" in q else {}
            return _R(200, json=f[p] | (sc or ({"pool_id": lid} if "pool_id=" in q else {})))
        if m == "GET" and ep and (p in em_r or isinstance(f.get(p), list)):
            return _R(200, json=em_r.get(p, []))
        if p == f"{v}/routing/config" and m == "PUT":
            return _R(200, json=f[p] | (b or {}))
        k = L if p.startswith((f"{L}/keyed", f"{ex}/budgets/")) else p
        return _R(202 if p == f"{V}/updates" else 200, json=f["syn" if k.endswith("/sync") else k])

    store, tx = creds.FileCredentialStore(tmp_path / "cfg"), httpx.MockTransport(handler)
    store.upsert_profile(ProfileConfig(name="default", api_url="https://api.test"), activate=True)
    store.save_session("default", StoredSession(access_token=SStr(_JWT), refresh_token=SStr("r1")))

    async def go(args, text=""):
        monkeypatch.setattr(sys, "stdin", io.StringIO(text))
        return await _run(shlex.split(args), store=store, transport=tx), *capsys.readouterr()

    cp0 = D(source_project_id=p2, expected_source_revision=1, expected_target_revision=2)
    cp_j, P, M, K = j(cp0 | D(expected_system_revision=1)), "providers", "manual-quota", "limits"
    pu, rt, lu, su = f"{P} update", "routing set", f"{K} update exa keyed search", "system update-"
    G, U, T, rr = "settings", "usage", "traces", f"retention run {pid} --data-class"
    errs = (
        f"{pu} exa --secret r1|{su}start --target-version 1.2.3 --token r2|{pu} exa|{pu} ../etc"
        f" --enabled|{pu} exa --body '{{\"priority\":10}}'|{pu} exa --enabled --disabled|{pu} exa"
        f" --body '{{\"enabled\":true}}' --disabled|{rt} --max-attempts 0|{rt} --body"
        f" '{{\"max_attempts\":2}}' --max-attempts 3|{M} set exa|{M} get exa --credential-id {kid}"
        f" --pool-id {lid}|{M} set exa --body '[1]'|{M} get exa --credential-id bad|{lu} --body"
        f' \'{{"provider":"brave","version":1}}\'|{K} history exa --limit 0|{T} get {pid} bad|'
        f"{rr} traces --cutoff bad|{su}plan --target-version 1\u0661.2.3|{su}start"
        f" --target-version 'bad\nsec-echo'|{pu} exa --body"
        ' \'{"exa_monthly_budget_usd":"bad"}\'|'
        f"{pu} exa --body '{{\"parallel_free_seed_usd\":{{}}}}'"
    )
    for cmd in errs.split("|"):
        rc_, out, err = await go(cmd)
        assert rc_ == 2 and all(x not in out + err for x in ("r1", "r2", "sec-echo"))
    gs = f"{P} reset-breaker exa|{M} delete exa|{G} copy-apply {pid} --body '{cp_j}'"
    for g_cmd in f"{gs}|{rr} traces|{su}start --target-version 1.2.3".split("|"):
        rc_, _, err = await go(f"{g_cmd} --json")
        assert rc_ == _io.ExitCode.USAGE and jl(err)["code"] == "confirmation_required"
    assert seen == []
    em = f"{P} list=no providers|{P} prices=no provider prices|{M} get exa=no manual|{K} history"
    em += f" exa=no limit history|{K} keys exa=no vault key usage|{T} list {pid}=no traces|"
    for c, want in (x.split("=", 1) for x in f"{em}{U} project {pid}=no usage".split("|")):
        assert want in (await go(f"{c} --output text"))[1]
    assert jl((await go(f"{M} get exa --json"))[1]) is None
    st["empty"], mqb = False, {k: v for k, v in f[f"{ex}/manual-quota"].items() if k[0] in "abcn"}
    (f_cp := tmp_path / "cp.json").write_text(cp_j, encoding="utf-8")
    wr_s = (
        f"{pu} exa --body '{{\"exa_monthly_budget_usd\":null}}' --disabled --reset-schedule monthly"
        f'=={{"enabled":false,"reset_schedule":"monthly","exa_monthly_budget_usd":null}}|{rt}'
        f' --body \'{{"fallback_policy":"first_only"}}\' --max-attempts 5=={{"fallback_policy":'
        f'"first_only","max_attempts":5}}|{M} set exa --credential-id {kid} --billing-start'
        f" 2026-12-01 --billing-end 2027-01-01 --allowance 50 --current-usage 10 --note ops=="
        f'{j(mqb)}|{lu} --body \'{{"version":1,"plan_name":null}}\'=={{"provider":"exa","auth_mode"'
        f':"keyed","operation":"search","version":1,"plan_name":null}}|{K} set-budget exa keyed'
        f' --body \'{{"version":1,"search_usd":"10"}}\'=={{"version":1,"period":"month",'
        f'"search_usd":"10","fetch_usd":"0"}}|{G} system-set --body \'{{"expected_revision":0,'
        f'"routing":{{"max_attempts":5}}}}\'|{G} project-set {pid} --body \'{{"expected_revision":1'
        f',"trace":null}}\'|{rr} usage --cutoff {_T} -y=={{"data_class":"usage","cutoff":"{_T}"}}|'
        f"{su}start --target-version 1.2.3 --channel beta --idempotency-key i1 -y=={{"
        f'"target_version":"1.2.3","channel":"beta","idempotency_key":"i1"}}'
    )
    out = ""
    for item in wr_s.split("|"):
        c, wj = item.split("==", 1) if "==" in item else (item, shlex.split(item)[-1])
        rc_, out, err = await go(f"{c} --json")
        assert rc_ == 0 and seen[-1][4] == jl(wj) and "pt-sec-999" not in out + err
    su_j = jl(out)
    assert su_j["job_id"] == "j1" and "progress_token" not in su_j
    assert su_j["has_progress_token"] is True
    d1 = jl((await go(f"{M} delete exa --credential-id {kid} -y --compact"))[1])
    assert d1["credential_id"] == kid and d1["deleted"]
    txs = (
        f"{P} list=p95=42ms,you  disabled|{P} get exa=tavily_key_env|{P} test exa=ok-probe|{P}"
        f" prices=keyless_cost=fetch=$0,cost=none|-y {P} reset-breaker exa=state=closed|routing get"
        f"=fallback_policy=chained|{M} get exa --credential-id {kid}=cred={kid}|{M} get exa"
        f" --pool-id {lid}=pool={lid}|{M} delete exa --pool-id {lid} -y=(pool {lid})|{K} get exa="
        f"budget=$10/$0/month|{K} sync exa=reason=cadence|{K} history exa --auth-mode keyed --limit"
        f" 9 --cursor c0=cur-h|{K} keys exa=oauth=True,rem=5/10,rem=5/?,rem=?/10,api_key  k3|{K}"
        f" sync-key exa {kid}=error=warn|{G} system-get=safety_limits:|{G} project-get {pid}="
        f"[project_override],trace.retention_days=-,execution.cache_enabled=False|{G} copy-preview"
        f" {pid} --body @-=source=1|{G} -y copy-apply {pid}"
        f" --body {shlex.quote(f'@{f_cp}')}=applied: audit=|{T} get {pid} {tid}=input: hi|{U}"
        f" project {pid} --limit 7=cost=$0.05|{T} list {pid} --limit 9 --operation search --outcome"
        f" error --cursor c1=cur-t|{U} project-dashboard {pid} --limit 8=fetch|{U} system-stats"
        f" --limit 5=totals=1|{U} system-dashboard=provider_limits|{rr} traces -y=error=partial|"
        f"system version=alembic_head: rev1|{su}plan --channel beta --target-version v1.2.3="
        f"active_job: j0|{su}start --target-version 1.2.3 -y=started update j1"
    )
    for c, ws in (x.split("=", 1) for x in txs.split("|")):
        rc_, out, err = await go(f"{c} --output text", cp_j)
        assert rc_ == 0 and "pt-sec-999" not in out + err and "None" not in out
        assert all(w in out for w in ws.split(","))
    qs = {(m, p, q) for m, p, _, q, _ in seen}
    want_qs = {
        ("PUT", f"{ex}/manual-quota", f"credential_id={kid}"),
        ("DELETE", f"{ex}/manual-quota", f"credential_id={kid}"),
        ("DELETE", f"{ex}/manual-quota", f"pool_id={lid}"),
        ("GET", f"{L}/history", "limit=9&auth_mode=keyed&cursor=c0"),
        ("GET", f"{pm}/traces", "limit=9&operation=search&outcome=error&cursor=c1"),
        ("GET", f"{pm}/usage", "limit=7"),
        ("GET", f"{pm}/dashboard", "limit=8"),
        ("GET", "/stats", "limit=5"),
        ("GET", "/dashboard", "limit=20"),
        ("GET", f"{V}/updates/plan", "channel=beta&target_version=v1.2.3"),
    }
    assert want_qs <= qs and all(req[2] == f"Bearer {_JWT}" for req in seen)


async def test_admin_cli_startup_is_lazy() -> None:
    async with AdminApiClient(PolywebApiClient("https://api.test")) as adm:
        assert adm._system is None
        sys_client = adm.system
        assert adm.system is sys_client
    src_root = str(Path(polyweb.__file__).resolve().parents[1])
    code = (
        "import sys; from polyweb.cli import admin; admin._build_parser(); "
        "from polyweb.services.admin_client import AdminApiClient; "
        "from polyweb.services.api_client import PolywebApiClient; "
        "AdminApiClient(PolywebApiClient('https://api.test')); "
        "assert 'polyweb.services.monitoring' not in sys.modules; "
        "assert 'polyweb.services.observability' not in sys.modules; "
        "assert 'polyweb.services.admin_system' not in sys.modules; "
        "assert 'exa_py' not in sys.modules"
    )
    prev = os.environ.get("PYTHONPATH")
    env = os.environ | {"PYTHONPATH": f"{src_root}{os.pathsep}{prev}" if prev else src_root}
    res = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env=env, check=False
    )
    assert res.returncode == 0, res.stderr
    from polyweb.cli import admin_ops
    from polyweb.services import monitoring, observability

    assert admin_ops._DEFAULT_RECENT_LIMIT == monitoring.DEFAULT_RECENT_LIMIT
    assert admin_ops._DEFAULT_TRACE_LIMIT == observability.DEFAULT_TRACE_LIMIT


async def test_admin_cli_serper_intent_commands_and_secret_safety(
    tmp_path, monkeypatch, capsys
) -> None:
    for k in [k for k in os.environ if k.startswith("POLYWEB_")]:
        monkeypatch.delenv(k, raising=False)
    pid = str(uuid4())
    seen: list[tuple[str, str, dict | None]] = []
    secret_stdin_val = "sk-or-stdin-super-secret-999"
    secret_env_val = "sk-or-env-super-secret-888"
    monkeypatch.setenv("TEST_INTENT_KEY", secret_env_val)

    cfg_resp = {
        "project_id": pid,
        "revision": 3,
        "system_revision": 1,
        "enabled": True,
        "base_url": "http://localhost:8080",
        "effective_base_url": "http://localhost:8080",
        "model": "typesafe/jev-1.14",
        "min_confidence": 0.75,
        "timeout_ms": 900,
        "api_key_configured": True,
        "system_api_key_configured": False,
    }
    test_resp = {
        "ok": True,
        "latency_ms": 11.5,
        "detail": "Classifier ready (selected scholar, confidence 0.96)",
        "selected_search_type": "scholar",
        "confidence": 0.96,
        "model": "typesafe/jev-1.14",
        "tested_at": _T,
    }

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content) if req.content else None
        seen.append((req.method, req.url.path, body))
        if req.url.path.endswith("/test-connection"):
            return _R(200, json=test_resp)
        return _R(200, json=cfg_resp)

    store, tx = creds.FileCredentialStore(tmp_path / "cfg"), httpx.MockTransport(handler)
    store.upsert_profile(ProfileConfig(name="default", api_url="https://api.test"), activate=True)
    store.save_session("default", StoredSession(access_token=SStr(_JWT), refresh_token=SStr("r1")))

    async def go(args: list[str], stdin_text: str = "") -> tuple[int, str, str]:
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin_text))
        rc = await _run(args, store=store, transport=tx)
        out = capsys.readouterr()
        return rc, out.out, out.err

    # 1. Reject raw --api-key CLI flag before any network call.
    rc, out, err = await go(
        ["serper-intent", "set", pid, "--expected-revision", "1", "--api-key", "sk-leak"]
    )
    assert rc != 0 and "sk-leak" not in out + err and seen == []

    # 2. GET config (text and json).
    rc, out, err = await go(["serper-intent", "get", pid, "--output", "text"])
    assert rc == 0 and "api_key_configured=True" in out and "http://localhost:8080" in out

    # 3. SET config with --secret-stdin (zero echo!).
    rc, out, err = await go(
        [
            "serper-intent",
            "set",
            pid,
            "--expected-revision",
            "2",
            "--enable",
            "--base-url",
            "http://localhost:8080",
            "--min-confidence",
            "0.75",
            "--timeout-ms",
            "900",
            "--secret-stdin",
            "--output",
            "json",
        ],
        stdin_text=f"{secret_stdin_val}\n",
    )
    assert rc == 0
    assert secret_stdin_val not in out + err
    assert seen[-1] == (
        "PUT",
        f"/api/v1/projects/{pid}/serper-intent/config",
        {
            "expected_revision": 2,
            "enabled": True,
            "base_url": "http://localhost:8080",
            "min_confidence": 0.75,
            "timeout_ms": 900,
            "api_key": secret_stdin_val,
        },
    )

    # 4. SET config with --clear-api-key.
    rc, out, err = await go(
        ["serper-intent", "set", pid, "--expected-revision", "3", "--clear-api-key"]
    )
    assert rc == 0
    assert seen[-1][2] == {"expected_revision": 3, "clear_api_key": True}

    # 5. TEST connection with --secret-env (zero echo!).
    rc, out, err = await go(
        [
            "serper-intent",
            "test",
            pid,
            "--base-url",
            "http://localhost:8080",
            "--secret-env",
            "TEST_INTENT_KEY",
            "--output",
            "text",
        ]
    )
    assert rc == 0 and "search_type=scholar" in out
    assert secret_env_val not in out + err
    assert seen[-1] == (
        "POST",
        f"/api/v1/projects/{pid}/serper-intent/test-connection",
        {"base_url": "http://localhost:8080", "api_key": secret_env_val},
    )

    # 6. Pre-validation rejects conflicting flags & invalid values BEFORE reading stdin.
    stdin_reads = 0

    class _SpyStdin:
        def isatty(self) -> bool:
            return False

        def read(self, _n: int = -1) -> str:
            nonlocal stdin_reads
            stdin_reads += 1
            return "sk-should-not-read\n"

    monkeypatch.setattr(sys, "stdin", _SpyStdin())
    for bad_args in (
        [
            "serper-intent",
            "set",
            pid,
            "--expected-revision",
            "1",
            "--clear-api-key",
            "--secret-stdin",
        ],
        [
            "serper-intent",
            "set",
            pid,
            "--expected-revision",
            "1",
            "--enable",
            "--disable",
            "--secret-stdin",
        ],
        ["serper-intent", "test", pid, "--base-url", "ftp://bad", "--secret-stdin"],
    ):
        rc_b = await _run(bad_args, store=store, transport=tx)
        assert rc_b != 0
    assert stdin_reads == 0
