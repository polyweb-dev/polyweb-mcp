"""Admin CLI commands for account vault keys, OAuth, pools, and project bindings/routing."""

import argparse
import os
from collections.abc import Collection
from decimal import Decimal
from typing import Any, Final

from pydantic import SecretStr

from polyweb.cli import _io
from polyweb.cli import admin as cli
from polyweb.models import credentials as mc
from polyweb.models import project_routing as mr
from polyweb.models import projects as mp
from polyweb.models import providers as mprov
from polyweb.models import vault as mv
from polyweb.services.admin_client import slug_segment as _slug
from polyweb.services.admin_client import uuid_segment as _uuid

_AUTH_MODES: Final = tuple(m.value for m in mc.CredentialAuthMode)
_CONTENTION_MODES: Final = ("equal", "ratio")
_BUDGET_PERIODS: Final = ("day", "week", "month")
_OPERATIONS: Final = tuple(o.value for o in mr.RoutingOperation)
_STRATEGIES: Final = tuple(s.value for s in mr.RoutingStrategy)


def _check_secret_flags(ns: argparse.Namespace) -> str | None:
    if ns.secret_stdin and ns.secret_env is not None:
        raise _io.CliUsageError("cannot combine --secret-stdin and --secret-env")
    if ns.secret_env is None:
        return None
    if not (ev := str(ns.secret_env).strip()) or ev not in os.environ:
        raise _io.CliUsageError("secret environment variable is missing or unset")
    return ev


def _read_secret(ns: argparse.Namespace) -> SecretStr:
    ev, st = _check_secret_flags(ns), bool(ns.secret_stdin)
    s = _io.read_secret_input(
        label="Provider API key", from_stdin=st, env_var=ev, allow_prompt=ev is None
    )
    return SecretStr(s)


def _parse_rate_limit(raw: str, *, flag: str) -> int | None:
    tok = raw.strip().lower()
    if tok in {"none", "unlimited"}:
        return None
    msg = f"{flag} must be a non-negative integer or 'unlimited'"
    try:
        val = int(tok)
    except ValueError as exc:
        raise _io.CliUsageError(msg) from exc
    if val < 0:
        raise _io.CliUsageError(msg)
    return val


def _rate_payload(
    raw_lim: str | None, win: int | None, *, prefix: str, require_pair: bool
) -> mv.PoolRate | None:
    if raw_lim is None and win is None:
        return None
    lf, wf = f"--{prefix}-limit", f"--{prefix}-window"
    if require_pair and (raw_lim is None or win is None):
        raise _io.CliUsageError(f"{lf} and {wf} must be provided together")
    if raw_lim is None:
        raise _io.CliUsageError(f"{wf} requires {lf}")
    return mv.PoolRate(
        limit=_parse_rate_limit(raw_lim, flag=lf), window_seconds=60 if win is None else win
    )


def _budget_payload(ns: argparse.Namespace, *, allow_clear: bool) -> tuple[bool, Any]:
    has_scalar = ns.budget_limit is not None or ns.budget_period is not None
    has_json, clear = ns.budget_json is not None, allow_clear and bool(ns.clear_budget)
    if sum((clear, has_json, has_scalar)) > 1:
        raise _io.CliUsageError("budget flags are mutually exclusive")
    if clear:
        return True, None
    if has_json:
        return True, _io.parse_json_arg(str(ns.budget_json), flag="--budget-json")
    if not has_scalar:
        return False, None
    if allow_clear and (ns.budget_limit is None or ns.budget_period is None):
        raise _io.CliUsageError("--budget-limit and --budget-period must be provided together")
    if ns.budget_limit is None:
        raise _io.CliUsageError("--budget-period requires --budget-limit")
    pl = {"limit": str(ns.budget_limit).strip(), "period": ns.budget_period or "month"}
    return True, mv.PoolBudget.model_validate(pl)


def _parse_order(raw: str) -> list[str]:
    parts = [item.strip() for item in raw.split(",")]
    if not parts or any(not item for item in parts):
        raise _io.CliUsageError("--order must be a comma-separated list of provider slugs")
    slugs = [_slug(item, label="provider") for item in parts]
    if len(set(slugs)) != len(slugs):
        raise _io.CliUsageError("--order must not contain duplicate providers")
    return slugs


def _ops_text(ops: Collection[str]) -> str:
    return ",".join(sorted(ops)) or "(none)"


def _rate_text(r: mv.PoolRate | None) -> str:
    lim = "unlimited" if r is None or r.limit is None else str(r.limit)
    return lim if r is None else f"{lim}/{r.window_seconds}s"


def _budget_text(b: mv.PoolBudget | None, used: Decimal | None = None) -> str:
    u = "" if used is None else f" used=${used}"
    return "none" if b is None else f"${b.limit}/{b.period}{u}"


def _key_row(k: mv.VaultKeyDetails) -> str:
    cap = f"  cap={_rate_text(k.capacity)}" if k.capacity is not None else ""
    hlth = f"  health={k.health}" if k.health else ""
    tm = f"  team={k.team_pool_label or k.team_pool_id}" if k.team_pool_id else ""
    base = f"{k.id}  {k.provider_type}  {k.auth_mode}  {k.status}  gen={k.generation}"
    return f"{base}  pools={k.pool_count}{cap}{hlth}{tm}  {k.label}"


def _oauth_status_text(s: mc.CredentialOAuthStatusRead) -> str:
    rows = [f"credential_id: {s.credential_id}", f"status: {s.status.value}"]
    if s.interval is not None:
        rows.append(f"interval: {s.interval}s")
    f1 = ("scopes", "connected_at", "access_expires_at")
    f2 = ("refreshed_at", "disconnected_at", "last_error_code")
    rows.extend(f"{k}: {v}" for k in (*f1, *f2) if (v := getattr(s, k)) is not None)
    return "\n".join(rows)


def _pool_row(p: mv.KeyPoolRead) -> str:
    proj, bdg = str(p.project_id or "unassigned"), _budget_text(p.budget, p.budget_used_usd)
    a = f"{p.id}  {p.provider_type}  project={proj}  ops={_ops_text(p.operations)}"
    return f"{a}  rate={_rate_text(p.rate)}  budget={bdg}  {p.label}"


def _op_limits_text(limits: dict[str, mv.OperationLimit]) -> str:
    parts: list[str] = []
    for op, lim in sorted(limits.items()):
        if isinstance(lim, mv.OperationRate):
            rl = "unlimited" if lim.rate_limit is None else str(lim.rate_limit)
            v = f"{rl}/{lim.rate_window_seconds}s"
        else:
            v = "unlimited" if lim is None else str(lim)
        parts.append(f"{op}={v}")
    return ", ".join(parts) or "(none)"


def _pool_detail(p: mv.KeyPoolRead) -> str:
    proj, bdg = str(p.project_id or "unassigned"), _budget_text(p.budget, p.budget_used_usd)
    rows = [
        f"id: {p.id}\ncredential_id: {p.credential_id}\nprovider: {p.provider_type}",
        f"label: {p.label}\nproject_id: {proj}\nrate: {_rate_text(p.rate)}",
        f"budget: {bdg}\noperations: {_ops_text(p.operations)}",
    ]
    if p.operation_limits is not None:
        rows.append(f"operation_limits: {_op_limits_text(p.operation_limits)}")
    return "\n".join(rows)


def _providers_text(pr: mprov.ProjectProvidersRead) -> str:
    if not pr.providers:
        return "no providers"
    rows: list[str] = []
    for pv in pr.providers:
        st = "enabled" if pv.enabled else ("available" if pv.available else "unavailable")
        ks, eff = "  [kill-switch]" if pv.kill_switch else "", _ops_text(pv.effective_operations)
        a = f"{pv.provider_type}  {st}  effective={eff}"
        rows.append(f"{a}  creds={len(pv.credentials)}  bindings={len(pv.bindings)}{ks}")
    return "\n".join(rows)


def _order_text(o: mr.ProjectOrderResponse) -> str:
    rows = [f"revision: {o.revision}"]
    for name, op in (("search", o.search), ("fetch", o.fetch)):
        ps = ",".join(i.provider for i in op.providers) or "(none)"
        na = f"  not_allowed={','.join(op.not_allowed)}" if op.not_allowed else ""
        rows.append(f"{name}: strategy={op.strategy.value}  providers={ps}{na}")
    return "\n".join(rows)


def _key_policy_fields(ns: argparse.Namespace, *, allow_clear: bool) -> dict[str, Any]:
    clear = allow_clear and bool(ns.clear_capacity)
    if clear and (ns.capacity_limit is not None or ns.capacity_window is not None):
        raise _io.CliUsageError("cannot combine --clear-capacity with capacity rate flags")
    rate = _rate_payload(
        ns.capacity_limit, ns.capacity_window, prefix="capacity", require_pair=allow_clear
    )
    out: dict[str, Any] = {}
    if clear or rate is not None:
        out["capacity"] = None if clear else rate
    for k in ("overcommit", "contention_mode"):
        if (v := getattr(ns, k)) is not None:
            out[k] = v
    return out


def _build_key_create(ctx: cli.AdminCliContext) -> mv.VaultKeyCreate:
    ns = ctx.ns
    mode = mc.CredentialAuthMode(ns.auth_mode)
    base: dict[str, Any] = {
        "provider_type": ns.provider,
        "label": ns.label,
        **_key_policy_fields(ns, allow_clear=False),
    }
    if mode is not mc.CredentialAuthMode.API_KEY:
        if ns.secret_stdin or ns.secret_env is not None:
            raise _io.CliUsageError(
                f"{mode.value} keys do not accept --secret-stdin or --secret-env"
            )
        body = mv.VaultKeyCreate.model_validate(base | {"auth_mode": mode, "secret": None})
        ctx.require_target()
        return body
    mv.VaultKeyCreate.model_validate(base | {"auth_mode": mode, "secret": SecretStr("x")})
    _check_secret_flags(ns)
    ctx.require_target()
    return mv.VaultKeyCreate.model_validate(base | {"auth_mode": mode, "secret": _read_secret(ns)})


def _pool_fields(ns: argparse.Namespace, *, allow_clear: bool) -> dict[str, Any]:
    clear_ol = allow_clear and bool(ns.clear_operation_limits)
    if clear_ol and ns.operation_limits_json is not None:
        raise _io.CliUsageError(
            "cannot combine --clear-operation-limits and --operation-limits-json"
        )
    out: dict[str, Any] = {} if ns.label is None else {"label": ns.label}
    rate = _rate_payload(ns.rate_limit, ns.rate_window, prefix="rate", require_pair=allow_clear)
    if rate is not None:
        out["rate"] = rate
    has_b, bval = _budget_payload(ns, allow_clear=allow_clear)
    if has_b:
        out["budget"] = bval
    if ns.operation is not None:
        out["operations"] = frozenset(ns.operation)
    if clear_ol:
        out["operation_limits"] = None
    elif ns.operation_limits_json is not None:
        ol = _io.parse_json_arg(str(ns.operation_limits_json), flag="--operation-limits-json")
        out["operation_limits"] = ol
    return out


async def _cmd_vault_keys(ctx: cli.AdminCliContext) -> int:
    cmd, ns = ctx.ns.subcmd, ctx.ns
    if cmd == "list":
        xs = await ctx.call(lambda a: a.vault.list_keys())
        return ctx.emit_list(xs, _key_row, "no vault keys")
    if cmd == "create":
        body = _build_key_create(ctx)
        k = await ctx.call(lambda a: a.vault.create_key(body))
        msg = f"created vault key {k.id} ({k.provider_type}, {k.auth_mode}): {k.label}"
        return ctx.emit(k, msg)
    kid = _uuid(str(ns.key_id), label="key_id")
    if cmd == "update":
        upd = _key_policy_fields(ns, allow_clear=True)
        if ns.label is not None:
            upd["label"] = ns.label
        if not upd:
            raise _io.CliUsageError("at least one field must be provided to update")
        ub = mv.VaultKeyUpdate.model_validate(upd)
        k = await ctx.call(lambda a: a.vault.update_key(kid, ub))
        return ctx.emit(k, f"updated vault key {k.id} ({k.provider_type}): {k.label}")
    if cmd == "rotate":
        _check_secret_flags(ns)
        ctx.require_target()
        ctx.confirm(f"Rotate vault key {kid} (expected generation {ns.expected_generation})?")
        rb = mc.CredentialRotate(
            expected_generation=ns.expected_generation, secret=_read_secret(ns)
        )
        k = await ctx.call(lambda a: a.vault.rotate_key(kid, rb))
        return ctx.emit(k, f"rotated vault key {k.id} ({k.provider_type}, gen={k.generation})")
    ctx.confirm(f"Delete vault key {kid} and its pools?")
    res = await ctx.call(lambda a: a.vault.delete_key(kid))
    ids = ", ".join(str(p.id) for p in res.deleted_pools)
    tail = f": {ids}" if ids else ""
    return ctx.emit(res, f"deleted vault key {kid} (deleted_pools={len(res.deleted_pools)}{tail})")


async def _cmd_vault_oauth(ctx: cli.AdminCliContext) -> int:
    cmd, kid = ctx.ns.subcmd, _uuid(str(ctx.ns.key_id), label="key_id")
    if cmd == "start":
        d = await ctx.call(lambda a: a.vault.start_oauth(kid))
        t = f"verification_uri: {d.verification_uri}\nuser_code: {d.user_code}"
        return ctx.emit(d, f"{t}\nexpires_in: {d.expires_in}s\ninterval: {d.interval}s")
    if cmd in {"poll", "status"}:
        s = await ctx.call(
            lambda a: a.vault.poll_oauth(kid) if cmd == "poll" else a.vault.oauth_status(kid)
        )
        return ctx.emit(s, _oauth_status_text(s))
    ctx.confirm(f"Disconnect OAuth for vault key {kid}?")
    await ctx.call(lambda a: a.vault.disconnect_oauth(kid))
    return ctx.emit({"disconnected": True, "key_id": kid}, f"disconnected OAuth for {kid}")


async def _cmd_vault_projects(ctx: cli.AdminCliContext) -> int:
    xs = await ctx.call(lambda a: a.vault.list_vault_projects())
    fmt = _ops_text
    return ctx.emit_list(
        xs,
        lambda p: f"{p.id}  {p.name}  available={fmt(p.available_providers)}",
        "no vault projects",
    )


async def _cmd_vault_teams(ctx: cli.AdminCliContext) -> int:
    ns = ctx.ns
    if ns.subcmd == "list":
        prov = _slug(str(ns.provider), label="provider_type")
        xs = await ctx.call(lambda a: a.vault.list_vault_teams(provider_type=prov))
        return ctx.emit_list(
            xs,
            lambda t: f"{t.id}  {t.provider_type}  keys={len(t.credential_ids)}  {t.label}",
            "no vault teams",
        )
    pl: dict[str, Any] = {"provider_type": ns.provider, "label": ns.label}
    if ns.pool_key:
        pl["pool_key"] = ns.pool_key
    t = await ctx.call(lambda a: a.vault.create_vault_team(mv.VaultTeamCreate.model_validate(pl)))
    return ctx.emit(t, f"created vault team {t.id} ({t.provider_type}): {t.label}")


async def _cmd_vault_key_team(ctx: cli.AdminCliContext) -> int:
    ns, kid = ctx.ns, _uuid(str(ctx.ns.key_id), label="key_id")
    if ns.subcmd == "set":
        tid = _uuid(str(ns.team_id), label="team_id")
        k = await ctx.call(lambda a: a.vault.assign_vault_key_team(kid, tid))
        return ctx.emit(k, f"assigned vault key {k.id} to team {k.team_pool_id}")
    k = await ctx.call(lambda a: a.vault.clear_vault_key_team(kid))
    return ctx.emit(k, f"cleared team mapping for vault key {k.id}")


async def _cmd_pools_by_key(ctx: cli.AdminCliContext) -> int:
    ns, kid = ctx.ns, _uuid(str(ctx.ns.key_id), label="key_id")
    if ns.subcmd == "list":
        xs = await ctx.call(lambda a: a.vault.list_pools(kid))
        return ctx.emit_list(xs, _pool_row, "no pools")
    pl = _pool_fields(ns, allow_clear=False)
    if ns.project is not None:
        pl["project_id"] = _uuid(str(ns.project), label="project_id")
    cb = mv.KeyPoolCreate.model_validate(pl)
    p = await ctx.call(lambda a: a.vault.create_pool(kid, cb))
    return ctx.emit(p, f"created pool {p.id} ({p.provider_type}): {p.label}")


async def _cmd_pool_item(ctx: cli.AdminCliContext) -> int:
    cmd, ns, pool_id = ctx.ns.subcmd, ctx.ns, _uuid(str(ctx.ns.pool_id), label="pool_id")
    if cmd == "get":
        return ctx.emit(p := await ctx.call(lambda a: a.vault.get_pool(pool_id)), _pool_detail(p))
    if cmd == "update":
        if not (upd := _pool_fields(ns, allow_clear=True)):
            raise _io.CliUsageError("at least one field must be provided to update")
        ub = mv.KeyPoolUpdate.model_validate(upd)
        p = await ctx.call(lambda a: a.vault.update_pool(pool_id, ub))
        return ctx.emit(p, f"updated pool {p.id} ({p.provider_type}): {p.label}")
    if cmd == "delete":
        ctx.confirm(f"Delete pool {pool_id}?")
        await ctx.call(lambda a: a.vault.delete_pool(pool_id))
        return ctx.emit({"deleted": True, "pool_id": pool_id}, f"deleted pool {pool_id}")
    if cmd == "unassign":
        ctx.confirm(f"Unassign pool {pool_id} from its project?")
        p = await ctx.call(lambda a: a.vault.unassign_pool(pool_id))
        return ctx.emit(p, f"unassigned pool {p.id}")
    pid = _uuid(str(ns.project), label="project_id")
    if cmd == "assign":
        p = await ctx.call(lambda a: a.vault.assign_pool(pool_id, pid))
        return ctx.emit(p, f"assigned pool {p.id} to project {p.project_id}")
    mv.PoolAssignment.model_validate(
        {"project_id": pid} | ({} if ns.label is None else {"label": ns.label})
    )
    p = await ctx.call(lambda a: a.vault.copy_pool(pool_id, pid, label=ns.label))
    return ctx.emit(p, f"copied pool to {p.id} in project {p.project_id}: {p.label}")


def _pp_row(p: mv.ProjectPoolRead) -> str:
    a = f"{p.pool_id}  {p.provider_type}  key={p.key_label}  ops={_ops_text(p.operations)}"
    b = _budget_text(p.budget, p.budget_used)
    return f"{a}  rate={_rate_text(p.rate)}  budget={b}  {p.label}"


def _bnd_row(b: mp.ProjectBindingRead) -> str:
    ops = _ops_text(b.enabled_operations)
    return f"{b.id}  {b.route_label}  cred={b.credential_id}  priority={b.priority}  ops={ops}"


def _crd_row(c: mc.ProjectCredentialRead) -> str:
    a = f"{c.id}  {c.provider_type}  {c.owner_scope.value}  {c.auth_mode}  {c.status}"
    return f"{a}  ops={_ops_text(c.permitted_operations)}  {c.label}"


async def _cmd_bindings(ctx: cli.AdminCliContext) -> int:
    cmd, ns, pid = ctx.ns.subcmd, ctx.ns, _uuid(str(ctx.ns.project_id), label="project_id")
    if cmd == "pools":
        xs = await ctx.call(lambda a: a.vault.list_project_pools(pid))
        return ctx.emit_list(xs, _pp_row, "no project pools")
    if cmd == "providers":
        pr = await ctx.call(lambda a: a.vault.get_project_providers(pid))
        return ctx.emit(pr, _providers_text(pr))
    if cmd == "list":
        xs = await ctx.call(lambda a: a.vault.list_project_bindings(pid))
        return ctx.emit_list(xs, _bnd_row, "no bindings")
    if cmd == "credentials":
        xs = await ctx.call(lambda a: a.vault.list_project_credentials(pid))
        return ctx.emit_list(xs, _crd_row, "no credentials")
    if cmd == "routing-get":
        ro = await ctx.call(lambda a: a.vault.get_project_routing_order(pid))
        return ctx.emit(ro, _order_text(ro))
    pl: dict[str, Any] = {"strategy": ns.strategy}
    if ns.order is not None:
        pl["order"] = _parse_order(str(ns.order))
    ub = mr.OperationOrderUpdate.model_validate(pl)
    ro = await ctx.call(lambda a: a.vault.set_project_routing_order(pid, ns.operation, ub))
    return ctx.emit(ro, _order_text(ro))


def _register_vault(sub: Any) -> None:
    vsub = cli.add_group(sub, "vault", help="Manage account vault keys and OAuth")
    ks = cli.add_group(vsub, "keys", fn=_cmd_vault_keys, help="Manage vault keys")
    cli.add_cmd(ks, "list", help="List vault keys")
    p_cr = cli.add_cmd(ks, "create", help="Create a vault key")
    for flag in ("--provider", "--label"):
        p_cr.add_argument(flag, required=True)
    p_cr.add_argument("--auth-mode", choices=_AUTH_MODES, default="api_key")
    p_up = cli.add_cmd(ks, "update", "key_id", help="Update a vault key")
    p_up.add_argument("--label", default=None)
    p_up.add_argument("--clear-capacity", action="store_true")
    for p in (p_cr, p_up):
        p.add_argument("--capacity-limit", default=None)
        p.add_argument("--capacity-window", type=_io.positive_int, default=None)
        oc = p.add_mutually_exclusive_group()
        for flag, val in (("--overcommit", True), ("--no-overcommit", False)):
            oc.add_argument(flag, dest="overcommit", action="store_const", const=val, default=None)
        p.add_argument("--contention-mode", choices=_CONTENTION_MODES, default=None)
    p_rot = cli.add_cmd(ks, "rotate", "key_id", help="Rotate a vault key secret")
    p_rot.add_argument("--expected-generation", required=True, type=_io.positive_int)
    for p in (p_cr, p_rot):
        p.add_argument("--secret-stdin", action="store_true")
        p.add_argument("--secret-env", default=None)
    cli.add_cmd(ks, "delete", "key_id", help="Delete a vault key")
    kt = cli.add_group(ks, "team", fn=_cmd_vault_key_team, help="Manage vault key team mapping")
    cli.add_cmd(kt, "set", "key_id", help="Assign team").add_argument("--team-id", required=True)
    cli.add_cmd(kt, "clear", "key_id", help="Clear team")
    ts = cli.add_group(vsub, "teams", fn=_cmd_vault_teams, help="Manage vault team pools")
    ptl = cli.add_cmd(ts, "list", help="List teams")
    ptc = cli.add_cmd(ts, "create", help="Create team")
    for p in (ptl, ptc):
        p.add_argument("--provider", default="scrapecreators")
    ptc.add_argument("--label", required=True)
    ptc.add_argument("--pool-key")
    osub = cli.add_group(vsub, "oauth", fn=_cmd_vault_oauth, help="Manage per-key OAuth flow")
    for name in ("start", "poll", "status", "disconnect"):
        cli.add_cmd(osub, name, "key_id", help=f"OAuth {name}")
    cli.add_cmd(vsub, "projects", fn=_cmd_vault_projects, help="List projects eligible for vault")


def _register_pools(sub: Any) -> None:
    ps = cli.add_group(sub, "pools", fn=_cmd_pool_item, help="Manage account vault key pools")
    cli.add_cmd(ps, "list", "key_id", fn=_cmd_pools_by_key, help="List pools for a vault key")
    p_cr = cli.add_cmd(ps, "create", "key_id", fn=_cmd_pools_by_key, help="Create a key pool")
    p_cr.add_argument("--label", required=True)
    p_cr.add_argument("--project", default=None)
    p_up = cli.add_cmd(ps, "update", "pool_id", help="Update a pool")
    p_up.add_argument("--label", default=None)
    for flag in ("--clear-budget", "--clear-operation-limits"):
        p_up.add_argument(flag, action="store_true")
    for p in (p_cr, p_up):
        p.add_argument("--rate-limit", default=None)
        p.add_argument("--rate-window", type=_io.positive_int, default=None)
        for flag in ("--budget-json", "--budget-limit", "--operation-limits-json"):
            p.add_argument(flag, default=None)
        p.add_argument("--budget-period", choices=_BUDGET_PERIODS, default=None)
        p.add_argument("--operation", action="append", choices=_OPERATIONS, default=None)
    for name in ("get", "delete", "unassign"):
        cli.add_cmd(ps, name, "pool_id", help=f"Pool {name}")
    for name in ("assign", "copy"):
        p = cli.add_cmd(ps, name, "pool_id", help=f"Pool {name}")
        p.add_argument("--project", required=True)
        if name == "copy":
            p.add_argument("--label", default=None)


def register(sub: Any) -> None:
    _register_vault(sub)
    _register_pools(sub)
    bs = cli.add_group(sub, "bindings", fn=_cmd_bindings, help="Project providers and routing")
    for name in ("pools", "providers", "list", "credentials", "routing-get"):
        cli.add_cmd(bs, name, "project_id", help=f"Project {name}")
    p_rs = cli.add_cmd(bs, "routing-set", "project_id", help="Set project provider routing order")
    p_rs.add_argument("operation", choices=_OPERATIONS)
    p_rs.add_argument("--strategy", required=True, choices=_STRATEGIES)
    p_rs.add_argument("--order", default=None)
