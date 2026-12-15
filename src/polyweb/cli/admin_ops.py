"""Admin CLI commands for settings, traces, usage dashboards, retention, and system updates."""

from __future__ import annotations

import argparse
import os
from typing import TYPE_CHECKING, Any, Final

from pydantic import SecretStr

from polyweb.cli import _io
from polyweb.cli import admin as cli
from polyweb.models import observability as mo
from polyweb.models import projects as mp
from polyweb.models import release as mr
from polyweb.models import retention as mret
from polyweb.models import schema_enums as mse
from polyweb.models import serper_intent_admin as msia
from polyweb.models import settings as ms
from polyweb.services.admin_client import trace_id_segment as _trace_id
from polyweb.services.admin_client import uuid_segment as _uuid

if TYPE_CHECKING:
    from polyweb.services import monitoring as mon

_DEFAULT_RECENT_LIMIT: Final[int] = 20
_DEFAULT_TRACE_LIMIT: Final[int] = 50


def _valid_semver(raw: str) -> str:
    ok = raw.isascii() and raw.isprintable() and mr.SEMVER_PATTERN.fullmatch(raw.removeprefix("v"))
    if not ok:
        raise _io.CliUsageError("target_version must be a valid semantic version")
    return raw


def _sys_settings_text(d: ms.SystemSettingsDocument) -> str:
    r, e, s, c = d.routing, d.execution, d.safety_limits, d.cache
    a = f"revision: {d.revision}  routing={r.fallback_policy.value}/{r.max_attempts}"
    t, f = e.default_timeout_seconds, e.max_fanout_concurrency
    b = f"exec: cache={e.cache_enabled}  timeout={t}s  fanout={f}  trace={d.trace.detail.value}"
    mt, mf, md = s.max_timeout_seconds, s.max_fanout_concurrency, s.max_trace_retention_days
    sl = f"safety_limits: timeout<={mt}s  fanout<={mf}  retention<={md}d"
    return f"{a}\n{b}\n{sl}\ncache: {c.backend.value}/{c.retrieval_mode.value}"


def _proj_settings_text(r: mp.SettingsResolution) -> str:
    hdr = f"project: {r.project_id or '-'}  sys={r.system_revision}  proj={r.project_revision}"
    rows = [
        f"{k}={'-' if v is None else v}"
        + (f" [{pv.value}]" if (pv := r.provenance_by_field.get(k)) else "")
        for k, v in sorted(r.effective_settings.items())
    ]
    return "\n".join([hdr, *rows])


def _copy_text(p: ms.SettingsCopyPreview | ms.SettingsCopyResult) -> str:
    revs = f"source={p.source_revision}  target={p.target_revision}  system={p.system_revision}"
    cnts = f"fields={len(p.fields)}  rejected={len(p.rejected)}  bindings={len(p.bindings)}"
    h = f"copy {p.source_project_id} -> {p.target_project_id}  mode={p.mode.value}"
    rows = [h, f"{revs}  {cnts}"]
    if isinstance(p, ms.SettingsCopyResult):
        rows.append(f"applied: audit={p.audit_event_id}  bindings_copied={len(p.bindings_copied)}")
    return "\n".join(rows)


def _trace_row(t: mo.TraceSummary) -> str:
    op, pv, ts = t.operation or "-", t.provider or "-", t.started_at.isoformat()
    return f"{t.trace_id}  {op}  {t.outcome.value}  {pv}  {t.duration_ms}ms  {ts}"


def _usage_row(u: mon.ProviderUsageTotal) -> str:
    cost = f"  cost=${u.cost_usd}" if u.cost_usd is not None else ""
    return f"{u.provider}  {u.operation.value}  units={u.total_units}  events={u.event_count}{cost}"


def _plan_text(p: mr.SystemUpdatePlanResponse) -> str:
    ins, pl, j = f"{p.installed.version} ({p.installed.channel})", p.plan, p.active_job
    rows = [f"installed: {ins}  channel={p.channel}  updater_configured={p.updater_configured}"]
    if p.available_version:
        rows.append(f"available_version: {p.available_version}")
    if pl is not None:
        dt = pl.total_estimated_downtime_seconds
        rows.append(f"plan: target={pl.target_version}  steps={len(pl.steps)}  downtime={dt}s")
    if j is not None:
        rows.append(f"active_job: {j.job_id} ({j.status})")
    if p.status_message:
        rows.append(f"status: {p.status_message}")
    return "\n".join(rows)


async def _cmd_settings(ctx: cli.AdminCliContext) -> int:
    cmd, ns = ctx.ns.subcmd, ctx.ns
    raw = {} if cmd.endswith("-get") else _io.parse_json_arg(str(ns.body), flag="--body")
    if cmd in {"system-get", "system-set"}:
        sb = None if cmd == "system-get" else ms.SystemSettingsUpdate.model_validate(raw)
        async with ctx.open_client() as a:
            s = a.system
            d = await (s.get_system_settings() if sb is None else s.put_system_settings(sb))
        return ctx.emit(d, _sys_settings_text(d))
    if cmd in {"copy-preview", "copy-apply"}:
        tid = _uuid(str(ns.target_project_id), label="target_project_id")
        cb = ms.SettingsCopyRequest.model_validate(raw)
        if cmd == "copy-preview":
            pv = await ctx.call(lambda a: a.system.preview_settings_copy(tid, cb))
            return ctx.emit(pv, _copy_text(pv))
        ctx.confirm(f"Apply settings copy from {cb.source_project_id} to project {tid}?")
        res = await ctx.call(lambda a: a.system.apply_settings_copy(tid, cb))
        return ctx.emit(res, _copy_text(res))
    pid = _uuid(str(ns.project_id), label="project_id")
    pb = None if cmd == "project-get" else ms.ProjectSettingsUpdate.model_validate(raw)
    async with ctx.open_client() as a:
        s = a.system
        r = await (s.get_project_settings(pid) if pb is None else s.put_project_settings(pid, pb))
    return ctx.emit(r, _proj_settings_text(r))


async def _cmd_traces(ctx: cli.AdminCliContext) -> int:
    ns, pid = ctx.ns, _uuid(str(ctx.ns.project_id), label="project_id")
    if ns.subcmd == "list":
        lm, op, oc, cur = ns.limit, ns.operation, ns.outcome, ns.cursor
        async with ctx.open_client() as a:
            s = a.system
            res = await s.list_project_traces(pid, limit=lm, operation=op, outcome=oc, cursor=cur)
        rows = [_trace_row(t) for t in res.items] or ["no traces"]
        tail = [f"next_cursor: {res.next_cursor}"] if res.next_cursor else []
        return ctx.emit(res, "\n".join([*rows, *tail]))
    tid = _trace_id(str(ns.trace_id))
    t = await ctx.call(lambda a: a.system.get_project_trace(pid, tid))
    rows = [_trace_row(t)]
    if t.error:
        rows.append(f"error: {t.error.type}: {t.error.message}")
    if t.input is not None:
        rows.append(f"input: {t.input}")
    sp = [f"  {s.stage}  {s.outcome.value}  {s.duration_ms}ms" for s in t.spans]
    return ctx.emit(t, "\n".join([*rows, f"spans: {len(t.spans)}", *sp]))


async def _cmd_usage(ctx: cli.AdminCliContext) -> int:
    cmd, lim = ctx.ns.subcmd, ctx.ns.limit
    if cmd in {"system-stats", "system-dashboard"}:
        if cmd == "system-stats":
            st: mon.StatsResponse = await ctx.call(lambda a: a.system.get_system_stats(limit=lim))
            tail: list[str] = []
        else:
            dash = await ctx.call(lambda a: a.system.get_system_dashboard(limit=lim))
            st, tail = dash, [f"provider_limits={len(dash.provider_limits)}"]
        a = f"totals={len(st.usage_totals)}  recent={len(st.recent_usage)}"
        hdr = f"{a}  quotas={len(st.latest_quota)}  health={len(st.latest_health)}"
        rows = [hdr, *(_usage_row(t) for t in st.usage_totals), *tail]
        return ctx.emit(st, "\n".join(rows))
    pid = _uuid(str(ctx.ns.project_id), label="project_id")
    async with ctx.open_client() as a:
        fn = a.system.get_project_usage if cmd == "project" else a.system.get_project_dashboard
        u = await fn(pid, limit=lim)
    hdr = f"project: {u.project_id}  recent={len(u.recent_usage)}"
    rows = [hdr, *(_usage_row(t) for t in u.totals)]
    return ctx.emit(u, "\n".join([*rows, *(() if u.totals or u.recent_usage else ("no usage",))]))


async def _cmd_retention(ctx: cli.AdminCliContext) -> int:
    ns, pid = ctx.ns, _uuid(str(ctx.ns.project_id), label="project_id")
    b = mret.RetentionRunRequest.model_validate({"data_class": ns.data_class, "cutoff": ns.cutoff})
    ctx.confirm(f"Purge {b.data_class.value} retention data for project {pid}?")
    r = await ctx.call(lambda a: a.system.run_project_retention(pid, b))
    err = f"  error={r.error_code}" if r.error_code else ""
    a = f"retention {r.id}  {r.data_class.value}  status={r.status.value}"
    return ctx.emit(r, f"{a}  deleted={r.deleted_rows}  cutoff={r.cutoff.isoformat()}{err}")


async def _cmd_system(ctx: cli.AdminCliContext) -> int:
    cmd, ns = ctx.ns.subcmd, ctx.ns
    if cmd == "version":
        b = await ctx.call(lambda a: a.system.get_system_version())
        a = f"version: {b.version} ({b.channel})\ngit_sha: {b.git_sha}"
        return ctx.emit(b, f"{a}\nalembic_head: {b.alembic_head}\nbuilt_at: {b.built_at}")
    if cmd == "update-plan":
        tv = None if ns.target_version is None else _valid_semver(str(ns.target_version))
        ch = ns.channel
        p = await ctx.call(lambda a: a.system.get_system_update_plan(channel=ch, target_version=tv))
        return ctx.emit(p, _plan_text(p))
    tv, ch, ik = _valid_semver(str(ns.target_version)), ns.channel, ns.idempotency_key
    req = mr.StartUpdateRequest(target_version=tv, channel=ch, idempotency_key=ik)
    ctx.confirm(f"Start system update to {tv}?")
    r = await ctx.call(lambda a: a.system.start_system_update(req))
    safe = r.model_dump(mode="json", exclude={"progress_token"}, exclude_none=True)
    safe["has_progress_token"] = r.progress_token is not None
    a = f"started update {r.job_id}  target={r.target_version}  status={r.status}"
    return ctx.emit(safe, f"{a}  steps={len(r.steps)}  progress_url={r.progress_url}")


def _serper_intent_text(cfg: msia.SerperIntentConfigResponse) -> str:
    hdr = f"project: {cfg.project_id}  revision={cfg.revision}  enabled={cfg.enabled}"
    url = f"base_url: {cfg.effective_base_url}  model={cfg.model}"
    thr = f"min_confidence={cfg.min_confidence}  timeout_ms={cfg.timeout_ms}"
    keys = (
        f"api_key_configured={cfg.api_key_configured}  "
        f"system_api_key_configured={cfg.system_api_key_configured}"
    )
    return "\n".join([hdr, url, thr, keys])


def _serper_intent_test_text(res: msia.SerperIntentTestResponse) -> str:
    status = "ok" if res.ok else "failed"
    sel = f"  search_type={res.selected_search_type}" if res.selected_search_type else ""
    conf = f"  confidence={res.confidence}" if res.confidence is not None else ""
    mod = f"  model={res.model}" if res.model else ""
    hdr = f"serper-intent test: {status}  latency_ms={res.latency_ms}{sel}{conf}{mod}"
    return f"{hdr}\n{res.detail}"


def _validate_optional_intent_secret_source(ns: argparse.Namespace) -> tuple[bool, str | None]:
    from_stdin = bool(ns.secret_stdin)
    env_raw = ns.secret_env
    if from_stdin and env_raw is not None:
        raise _io.CliUsageError("cannot combine --secret-stdin and --secret-env")
    if not from_stdin and env_raw is None:
        return False, None
    env_var: str | None = None
    if env_raw is not None:
        env_var = str(env_raw).strip()
        if not env_var or env_var not in os.environ:
            raise _io.CliUsageError("secret environment variable is missing or unset")
    return from_stdin, env_var


def _read_optional_intent_secret(from_stdin: bool, env_var: str | None) -> SecretStr | None:
    if not from_stdin and env_var is None:
        return None
    secret = _io.read_secret_input(
        label="Serper intent API key",
        from_stdin=from_stdin,
        env_var=env_var,
        allow_prompt=False,
    )
    return SecretStr(secret)


_SERPER_INTENT_RESET_PAIRS: Final[tuple[tuple[str, str, str], ...]] = (
    ("base_url", "reset_base_url", "--base-url"),
    ("model", "reset_model", "--model"),
    ("min_confidence", "reset_min_confidence", "--min-confidence"),
    ("timeout_ms", "reset_timeout_ms", "--timeout-ms"),
)


def _serper_intent_enabled_override(ns: argparse.Namespace) -> tuple[bool, bool | None]:
    flags = sum((bool(ns.enable), bool(ns.disable), bool(ns.reset_enabled)))
    if flags > 1:
        raise _io.CliUsageError("cannot combine --enable, --disable, and --reset-enabled")
    if ns.enable:
        return True, True
    if ns.disable:
        return True, False
    if ns.reset_enabled:
        return True, None
    return False, None


def _serper_intent_set_payload(
    ns: argparse.Namespace, ctx: cli.AdminCliContext
) -> msia.SerperIntentConfigUpdate:
    from_stdin, env_var = _validate_optional_intent_secret_source(ns)
    has_secret_input = from_stdin or env_var is not None
    if has_secret_input and ns.clear_api_key:
        raise _io.CliUsageError("cannot combine --clear-api-key with --secret-stdin/--secret-env")
    payload: dict[str, Any] = {"expected_revision": ns.expected_revision}
    has_enabled, enabled_val = _serper_intent_enabled_override(ns)
    if has_enabled:
        payload["enabled"] = enabled_val
    for attr, reset_attr, flag in _SERPER_INTENT_RESET_PAIRS:
        val, reset = getattr(ns, attr), bool(getattr(ns, reset_attr))
        if val is not None and reset:
            raise _io.CliUsageError(f"cannot combine {flag} and --{reset_attr.replace('_', '-')}")
        if val is not None:
            payload[attr] = val
        elif reset:
            payload[attr] = None
    if ns.clear_api_key:
        payload["clear_api_key"] = True
    validated = msia.SerperIntentConfigUpdate.model_validate(payload)
    ctx.require_target()
    api_key = _read_optional_intent_secret(from_stdin, env_var)
    if api_key is None:
        return validated
    payload["api_key"] = api_key
    return msia.SerperIntentConfigUpdate.model_validate(payload)


async def _cmd_serper_intent(ctx: cli.AdminCliContext) -> int:
    cmd, ns = ctx.ns.subcmd, ctx.ns
    pid = _uuid(str(ns.project_id), label="project_id")
    if cmd == "get":
        cfg = await ctx.call(lambda a: a.system.get_project_serper_intent_config(pid))
        return ctx.emit(cfg, _serper_intent_text(cfg))
    if cmd == "set":
        body = _serper_intent_set_payload(ns, ctx)
        cfg = await ctx.call(lambda a: a.system.put_project_serper_intent_config(pid, body))
        return ctx.emit(cfg, _serper_intent_text(cfg))
    from_stdin, env_var = _validate_optional_intent_secret_source(ns)
    test_payload: dict[str, Any] = {}
    for attr in ("base_url", "model", "min_confidence", "timeout_ms", "query"):
        if (val := getattr(ns, attr)) is not None:
            test_payload[attr] = val
    req = msia.SerperIntentTestRequest.model_validate(test_payload)
    ctx.require_target()
    api_key = _read_optional_intent_secret(from_stdin, env_var)
    if api_key is not None:
        test_payload["api_key"] = api_key
        req = msia.SerperIntentTestRequest.model_validate(test_payload)
    res = await ctx.call(lambda a: a.system.test_project_serper_intent_connection(pid, req))
    return ctx.emit(res, _serper_intent_test_text(res))


def register(sub: Any) -> None:
    add, grp = cli.add_cmd, cli.add_group
    ss = grp(sub, "settings", fn=_cmd_settings, help="Manage system and project settings")
    add(ss, "system-get", help="Get system settings")
    add(ss, "project-get", "project_id", help="Get project settings")
    s_pos = {"system-set": (), "project-set": ("project_id",)}
    for n in ("system-set", "project-set", "copy-preview", "copy-apply"):
        p = add(ss, n, *s_pos.get(n, ("target_project_id",)), help=f"Settings {n}")
        p.add_argument("--body", required=True)
    ts = grp(sub, "traces", fn=_cmd_traces, help="Inspect project traces")
    p_tl = add(ts, "list", "project_id", help="List project traces")
    p_tl.add_argument("--limit", type=_io.positive_int, default=_DEFAULT_TRACE_LIMIT)
    p_tl.add_argument("--operation", choices=tuple(o.value for o in mo.TraceOperation))
    p_tl.add_argument("--outcome", choices=tuple(o.value for o in mo.TraceOutcome))
    p_tl.add_argument("--cursor")
    add(ts, "get", "project_id", "trace_id", help="Get trace detail")
    us = grp(sub, "usage", fn=_cmd_usage, help="View usage dashboards")
    for n in ("project", "project-dashboard", "system-stats", "system-dashboard"):
        p = add(us, n, *(("project_id",) if n.startswith("project") else ()), help=f"Usage {n}")
        p.add_argument("--limit", type=_io.positive_int, default=_DEFAULT_RECENT_LIMIT)
    rs = grp(sub, "retention", fn=_cmd_retention, help="Run project data retention")
    p_rr = add(rs, "run", "project_id", help="Run project retention purge")
    p_rr.add_argument(
        "--data-class", required=True, choices=tuple(c.value for c in mse.RetentionDataClass)
    )
    p_rr.add_argument("--cutoff")
    sy = grp(sub, "system", fn=_cmd_system, help="System version and host updates")
    add(sy, "version", help="Get running system version")
    p_up, p_us = add(sy, "update-plan", help="Update plan"), add(sy, "update-start", help="Start")
    p_up.add_argument("--target-version")
    p_us.add_argument("--target-version", required=True)
    p_us.add_argument("--idempotency-key")
    for p in (p_up, p_us):
        p.add_argument("--channel", choices=("stable", "beta", "nightly"))
    si = grp(
        sub,
        "serper-intent",
        fn=_cmd_serper_intent,
        help="Manage per-project Serper search-intent routing and classifier credentials",
    )
    add(si, "get", "project_id", help="Get project Serper search-intent configuration")
    p_sis = add(si, "set", "project_id", help="Update project Serper search-intent configuration")
    p_sis.add_argument("--expected-revision", type=int, required=True)
    p_sis.add_argument("--enable", action="store_true")
    p_sis.add_argument("--disable", action="store_true")
    p_sis.add_argument("--reset-enabled", action="store_true")
    p_sis.add_argument("--base-url")
    p_sis.add_argument("--reset-base-url", action="store_true")
    p_sis.add_argument("--model")
    p_sis.add_argument("--reset-model", action="store_true")
    p_sis.add_argument("--min-confidence", type=float)
    p_sis.add_argument("--reset-min-confidence", action="store_true")
    p_sis.add_argument("--timeout-ms", type=int)
    p_sis.add_argument("--reset-timeout-ms", action="store_true")
    p_sis.add_argument("--secret-stdin", action="store_true")
    p_sis.add_argument("--secret-env")
    p_sis.add_argument("--clear-api-key", action="store_true")
    p_sit = add(si, "test", "project_id", help="Test project Serper intent classifier endpoint")
    p_sit.add_argument("--base-url")
    p_sit.add_argument("--model")
    p_sit.add_argument("--min-confidence", type=float)
    p_sit.add_argument("--timeout-ms", type=int)
    p_sit.add_argument("--query")
    p_sit.add_argument("--secret-stdin", action="store_true")
    p_sit.add_argument("--secret-env")
