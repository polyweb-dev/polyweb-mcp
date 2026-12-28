"""Admin CLI commands for providers, global routing, manual quotas, and provider limits."""

import argparse
from typing import Any, Final

from polyweb.cli import _io
from polyweb.cli import admin as cli
from polyweb.configuration import provider_config as pcfg
from polyweb.models import contracts as mc
from polyweb.models import provider_limits as ml
from polyweb.models import quota_api as mq
from polyweb.services.admin_client import slug_segment as _slug
from polyweb.services.admin_client import uuid_segment as _uuid

_AUTH_MODES: Final = tuple(m.value for m in ml.AuthMode)
_MQ_FIELDS: Final = ("billing_start", "billing_end", "allowance", "current_usage", "note")


def _merge_body(ns: argparse.Namespace, fs: tuple[str, ...], *, req: bool = True) -> dict[str, Any]:
    extra = {k: v for k in fs if (v := getattr(ns, k)) is not None}
    data = _io.parse_json_arg(str(ns.body), flag="--body") if ns.body is not None else {}
    if dup := sorted(set(data) & set(extra)):
        raise _io.CliUsageError(f"duplicate fields in --body and flags: {', '.join(dup)}")
    if not (merged := {**data, **extra}) and req:
        raise _io.CliUsageError("at least one field must be provided to update")
    return merged


def _prov_row(p: mc.ProviderStatusResponse, *, detail: bool = False) -> str:
    st, hl = "enabled" if p.enabled else "disabled", p.health.value if p.health else "unknown"
    p95 = f"  p95={p.latency_p95_ms}ms" if p.latency_p95_ms is not None else ""
    a = f"{p.provider_id}  {st}  mask={p.enable_mask}/{p.support_mask}  health={hl}"
    row = f"{a}  breaker={p.circuit_breaker.state.value}  secret={p.secret_presence.value}{p95}"
    if not detail:
        return row
    rs = f"\nreset_schedule: {p.reset_schedule}" if p.reset_schedule else ""
    tk = f"\ntavily_key_environment: {p.tavily_key_environment}" if p.tavily_key_environment else ""
    return f"{row}{rs}{tk}"


def _price_row(p: mc.ProviderPriceRead) -> str:
    c = ",".join(f"{k.value}=${v}" for k, v in sorted(p.call_cost_usd.items())) or "none"
    kl = ",".join(f"{k.value}=${v}" for k, v in sorted(p.keyless_call_cost_usd.items()))
    tail = f"  keyless_cost={kl}" if kl else ""
    return f"{p.provider_id}  free={p.free}  keyless={p.keyless}  cost={c}{tail}"


def _mq_text(m: mc.ManualQuotaResponse | None) -> str:
    if m is None:
        return "no manual quota configured"
    pct = f" ({m.remaining_percent}%)" if m.remaining_percent is not None else ""
    tag = ("cred", m.credential_id) if m.credential_id else ("pool", m.pool_id)
    sc, nt = f"  {tag[0]}={tag[1]}" if tag[1] else "", f"  note={m.note}" if m.note else ""
    a = f"{m.provider}  {m.billing_start}..{m.billing_end}  rem={m.remaining}/{m.allowance}{pct}"
    return f"{a}  used={m.current_usage}{sc}{nt}"


def _auth_balance_text(a: mq.USDAuthLimits) -> str:
    p, d = a.aggregate_pool, a.detail
    if p and p.remaining is not None:
        rem, alw, u = p.remaining, p.allowance, p.native_unit
    elif d and d.native_balance is not None:
        rem, alw, u = d.native_balance, d.native_allowance, d.native_unit
    else:
        return ""
    ul = {mc.UnitKind.CREDIT: " credits", mc.UnitKind.REQUEST: " requests", mc.UnitKind.USD: " USD"}
    t = f"/{alw}" if alw is not None else ""
    return f"  remaining={rem}{t}{ul.get(u, '') if u else ''}"


def _limits_text(lim: mq.USDProviderLimits) -> str:
    rows = [f"provider: {lim.provider}  active={lim.active_auth_mode.value}  v={lim.version}"]
    for a in lim.auths:
        vs = ",".join(f"{v.operation.value}:{v.state}" for v in a.usd_views) or "none"
        g = a.grants
        gr = f"  budget=${g.search_granted_usd}/${g.fetch_granted_usd}/{g.period}" if g else ""
        bal = _auth_balance_text(a)
        rows.append(f"{a.auth_mode.value}  avail={a.transport_available}  views={vs}{bal}{gr}")
    return "\n".join(rows)


def _key_bal(b: mq.USDNativePool | None) -> str:
    if b is None or (b.remaining is None and b.allowance is None):
        return ""
    rem = "?" if b.remaining is None else str(b.remaining)
    alw = "?" if b.allowance is None else str(b.allowance)
    return f"  rem={rem}/{alw}"


def _parse_provider_update(ns: argparse.Namespace) -> pcfg.ProviderConfigUpdate:
    payload = _merge_body(ns, ("enabled", "reset_schedule"))
    try:
        ub = pcfg.ProviderConfigUpdate.model_validate(payload)
    except (ArithmeticError, TypeError):
        raise _io.CliUsageError("invalid decimal value in provider update") from None
    if "priority" in ub.model_fields_set:
        raise _io.CliUsageError("provider priority is no longer supported")
    return ub


async def _cmd_providers(ctx: cli.AdminCliContext) -> int:
    cmd, ns = ctx.ns.subcmd, ctx.ns
    if cmd == "list":
        xs = await ctx.call(lambda a: a.system.list_providers())
        return ctx.emit_list(xs, _prov_row, "no providers")
    if cmd == "prices":
        xs = await ctx.call(lambda a: a.system.list_provider_prices())
        return ctx.emit_list(xs, _price_row, "no provider prices")
    pid = _slug(str(ns.provider_id), label="provider_id")
    if cmd in {"get", "update"}:
        ub = _parse_provider_update(ns) if cmd == "update" else None
        async with ctx.open_client() as adm:
            s = adm.system
            p = await (s.get_provider(pid) if ub is None else s.patch_provider(pid, ub))
        return ctx.emit(p, _prov_row(p, detail=True))
    if cmd == "test":
        r = await ctx.call(lambda a: a.system.test_provider(pid))
        det = f"  {r.detail}" if r.detail else ""
        msg = f"{r.provider}  ok={r.ok}  status={r.status.value}  latency={r.latency_ms}ms{det}"
        return ctx.emit(r, msg)
    ctx.confirm(f"Reset circuit breaker for provider {pid}?")
    cb = await ctx.call(lambda a: a.system.reset_circuit_breaker(pid))
    return ctx.emit(cb, f"reset circuit breaker for {cb.provider}: state={cb.state.value}")


async def _cmd_routing(ctx: cli.AdminCliContext) -> int:
    ns = ctx.ns
    if ns.subcmd == "get":
        r = await ctx.call(lambda a: a.system.get_routing_config())
    else:
        fs = ("fallback_policy", "max_attempts")
        ub = mc.RoutingConfigUpdate.model_validate(_merge_body(ns, fs))
        r = await ctx.call(lambda a: a.system.put_routing_config(ub))
    return ctx.emit(r, f"fallback_policy={r.fallback_policy.value}  max_attempts={r.max_attempts}")


async def _cmd_manual_quota(ctx: cli.AdminCliContext) -> int:
    cmd, ns, pid = ctx.ns.subcmd, ctx.ns, _slug(str(ctx.ns.provider_id), label="provider_id")
    cid = None if ns.credential_id is None else _uuid(str(ns.credential_id), label="credential_id")
    lid = None if ns.pool_id is None else _uuid(str(ns.pool_id), label="pool_id")
    if cmd == "get":
        r = await ctx.call(lambda a: a.system.get_manual_quota(pid, credential_id=cid, pool_id=lid))
        return ctx.emit(r, _mq_text(r))
    if cmd == "set":
        b = mc.ManualQuotaUpdate.model_validate(_merge_body(ns, _MQ_FIELDS, req=False))
        async with ctx.open_client() as a:
            r = await a.system.put_manual_quota(pid, b, credential_id=cid, pool_id=lid)
        return ctx.emit(r, _mq_text(r))
    sc = f" (credential {cid})" if cid else (f" (pool {lid})" if lid else "")
    ctx.confirm(f"Delete manual quota for provider {pid}{sc}?")
    await ctx.call(lambda a: a.system.delete_manual_quota(pid, credential_id=cid, pool_id=lid))
    ex = {k: v for k, v in (("credential_id", cid), ("pool_id", lid)) if v is not None}
    out = {"deleted": True, "provider_id": pid, **ex}
    return ctx.emit(out, f"deleted manual quota for {pid}{sc}")


async def _cmd_limits_read(ctx: cli.AdminCliContext) -> int:
    cmd, ns, pid = ctx.ns.subcmd, ctx.ns, _slug(str(ctx.ns.provider_id), label="provider_id")
    if cmd == "get":
        r = await ctx.call(lambda a: a.system.get_provider_limits(pid))
        return ctx.emit(r, _limits_text(r))
    if cmd == "history":
        am, lm, cur = ns.auth_mode, ns.limit, ns.cursor
        async with ctx.open_client() as adm:
            h = await adm.system.get_limit_history(pid, auth_mode=am, limit=lm, cursor=cur)
        rows = [
            f"{e.observed_at.isoformat()}  {e.auth_mode.value}  {e.operation or '-'}  "
            f"{e.reason}  src={e.source}"
            for e in h.events
        ] or ["no limit history"]
        tail = [f"next_cursor: {h.next_cursor}"] if h.next_cursor else []
        return ctx.emit(h, "\n".join([*rows, *tail]))
    xs = await ctx.call(lambda a: a.system.list_vault_key_usage(pid))
    rows = [
        f"{k.key_id}  {k.auth_mode.value}"
        f"{'' if k.oauth_connected is None else f'  oauth={k.oauth_connected}'}"
        f"{_key_bal(k.balance)}  {k.label}"
        for k in xs
    ]
    return ctx.emit(xs, "\n".join(rows) or "no vault key usage")


async def _cmd_limits_write(ctx: cli.AdminCliContext) -> int:
    cmd, ns, pid = ctx.ns.subcmd, ctx.ns, _slug(str(ctx.ns.provider_id), label="provider_id")
    if cmd in {"update", "set-budget"}:
        am, raw = ns.auth_mode, _io.parse_json_arg(str(ns.body), flag="--body")
        if cmd == "update":
            op = ns.operation
            pl = {"provider": pid, "auth_mode": am, "operation": op, **raw}
            ub = ml.LimitRecordUpdate.model_validate(pl)
            if (ub.provider, ub.auth_mode.value, ub.operation.value) != (pid, am, op):
                raise _io.CliUsageError("limit body must match path provider/auth_mode/operation")
            r = await ctx.call(lambda a: a.system.patch_provider_limit(pid, am, op, ub))
        else:
            bb = mq.USDBudgetPayload.model_validate(raw)
            r = await ctx.call(lambda a: a.system.put_usd_budget(pid, am, bb))
        return ctx.emit(r, _limits_text(r))
    if cmd == "sync":
        sr = await ctx.call(lambda a: a.system.sync_provider_limits(pid))
    else:
        kid = _uuid(str(ns.key_id), label="key_id")
        sr = await ctx.call(lambda a: a.system.sync_vault_key_limits(pid, kid))
    ex = "".join(f"  {k}={v}" for k, v in (("reason", sr.reason), ("error", sr.error_code)) if v)
    msg = f"{sr.provider}  status={sr.status}  changed={sr.changed}  stale={sr.stale}{ex}"
    return ctx.emit(sr, msg)


def _register_limits(sub: Any) -> None:
    add = cli.add_cmd
    ls = cli.add_group(sub, "limits", fn=_cmd_limits_read, help="Manage provider limits")
    for n in ("get", "keys", "sync"):
        add(ls, n, "provider_id", fn=_cmd_limits_write if n == "sync" else None, help=f"Limits {n}")
    p_lh = add(ls, "history", "provider_id", help="Provider limit history")
    p_lh.add_argument("--auth-mode", choices=_AUTH_MODES)
    p_lh.add_argument("--limit", type=_io.positive_int, default=ml.DEFAULT_HISTORY_PAGE_SIZE)
    p_lh.add_argument("--cursor")
    ops = tuple(o.value for o in ml.LimitOperation)
    for n, with_op in (("update", True), ("set-budget", False)):
        p = add(ls, n, "provider_id", fn=_cmd_limits_write, help=f"Limits {n}")
        p.add_argument("auth_mode", choices=_AUTH_MODES)
        if with_op:
            p.add_argument("operation", choices=ops)
        p.add_argument("--body", required=True)
    add(ls, "sync-key", "provider_id", "key_id", fn=_cmd_limits_write, help="Sync vault key")


def register(sub: Any) -> None:
    add, grp = cli.add_cmd, cli.add_group
    ps = grp(sub, "providers", fn=_cmd_providers, help="Manage providers and breakers")
    for n in ("list", "prices"):
        add(ps, n, help=f"Providers {n}")
    for n in ("get", "test", "reset-breaker"):
        add(ps, n, "provider_id", help=f"Provider {n}")
    p_up = add(ps, "update", "provider_id", help="Update provider config")
    en = p_up.add_mutually_exclusive_group()
    for f, v in (("--enabled", True), ("--disabled", False)):
        en.add_argument(f, dest="enabled", action="store_const", const=v)
    for f in ("--reset-schedule", "--body"):
        p_up.add_argument(f)
    rs = grp(sub, "routing", fn=_cmd_routing, help="Manage global routing defaults")
    add(rs, "get", help="Get global routing config")
    p_rs = add(rs, "set", help="Set global routing config")
    p_rs.add_argument("--body")
    p_rs.add_argument("--fallback-policy", choices=tuple(f.value for f in mc.FallbackPolicy))
    p_rs.add_argument("--max-attempts", type=_io.positive_int)
    mqs = grp(sub, "manual-quota", fn=_cmd_manual_quota, help="Manage manual quotas")
    for n in ("get", "set", "delete"):
        p = add(mqs, n, "provider_id", help=f"Manual quota {n}")
        sc = p.add_mutually_exclusive_group()
        for f in ("--credential-id", "--pool-id"):
            sc.add_argument(f)
        if n == "set":
            for f in ("--body", *(f"--{k.replace('_', '-')}" for k in _MQ_FIELDS)):
                p.add_argument(f)
    _register_limits(sub)
