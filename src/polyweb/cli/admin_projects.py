"""Admin CLI commands for projects, memberships, permissions, and project API keys."""

import sys
from typing import Any, Final

from polyweb.cli import _io
from polyweb.cli import admin as cli
from polyweb.models import projects as mp
from polyweb.services.admin_client import uuid_segment as _uuid

_ONE_TIME_WARN: Final = "Store this key securely; it will not be shown again."
_MEMBER_ROLES: Final = ("admin", "developer", "project_admin", "project_member")


def _mem_row(m: mp.ProjectMemberRead) -> str:
    tag = "  [owner]" if m.provider_owner else ""
    return f"{m.user_id}  {m.email}  {m.role}  {m.status.value}  perms={m.permissions}{tag}"


def _emit_issued(fmt: _io.OutputFormat, k: mp.ProjectApiKeyIssued) -> int:
    if fmt != "text":
        _io.emit_json(k.model_dump(mode="json", exclude_none=True), compact=fmt == "compact")
        return _io.ExitCode.OK
    print(_ONE_TIME_WARN, file=sys.stderr)
    exp = k.expires_at.isoformat() if k.expires_at is not None else "never"
    rot = f"\nrotated_from_id: {k.rotated_from_id}" if k.rotated_from_id else ""
    sc = ", ".join(sorted(k.scopes))
    print(f"id: {k.id}\nlabel: {k.label}\nprefix: {k.prefix}\nscopes: {sc}\nexpires_at: {exp}")
    print(f"key: {k.key.get_secret_value()}{rot}")
    return _io.ExitCode.OK


async def _cmd_projects(ctx: cli.AdminCliContext) -> int:
    cmd, ns = ctx.ns.subcmd, ctx.ns
    if cmd == "list":
        async with ctx.open_client() as adm:
            fn = adm.projects.list_system_projects if ns.system else adm.projects.list_projects
            xs = await fn(include_archived=not ns.active_only)
        return ctx.emit_list(xs, lambda p: f"{p.id}  {p.slug}  {p.status}  {p.name}", "no projects")
    if cmd == "create":
        d = {"name": ns.name, "slug": ns.slug}
        d |= {"initial_admin_user_id": ns.admin_user_id, "initial_admin_email": ns.admin_email}
        p = await ctx.call(lambda a: a.projects.create_project(mp.ProjectCreate.model_validate(d)))
        return ctx.emit(p, f"created project {p.id} ({p.slug}): {p.name}")
    pid = _uuid(str(ns.project_id), label="project_id")
    if cmd == "archive":
        ctx.confirm(f"Archive project {pid}?")
        p = await ctx.call(lambda a: a.projects.archive_project(pid))
        return ctx.emit(p, f"archived project {p.id} ({p.slug})")
    if cmd == "access":
        acc = await ctx.call(lambda a: a.projects.get_access(pid))
        rs, ps = ", ".join(acc.roles) or "(none)", ", ".join(acc.permissions) or "(none)"
        t = f"project: {acc.project_id} rev={acc.policy_revision}\nroles: {rs}\npermissions: {ps}"
        return ctx.emit(acc, t)
    if cmd == "provider-owner":
        o = await ctx.call(lambda a: a.projects.get_provider_owner(pid))
        u = f" ({o.username})" if o and o.username else ""
        t = "no provider owner assigned" if o is None else f"provider_owner: {o.user_id}{u}"
        return ctx.emit(o, t)
    chg = mp.ProviderOwnerChange.model_validate({"user_id": ns.user_id})
    ctx.confirm(f"Transfer provider owner of {pid} to {chg.user_id}?")
    r = await ctx.call(lambda a: a.projects.transfer_provider_owner(pid, chg))
    t = f"transferred owner to {r.user_id} (unassigned_pools={len(r.unassigned_pools)})"
    return ctx.emit(r, t)


async def _cmd_members(ctx: cli.AdminCliContext) -> int:
    cmd, ns, pid = ctx.ns.subcmd, ctx.ns, _uuid(str(ctx.ns.project_id), label="project_id")
    if cmd == "list":
        xs = await ctx.call(lambda a: a.projects.list_members(pid))
        return ctx.emit_list(xs, _mem_row, "no members")
    if cmd == "add":
        am = {"user_id": ns.user_id, "email": ns.email}
        am |= {"initial_role": ns.role, "permissions": ns.permissions}
        b = mp.ProjectMemberAdd.model_validate({k: v for k, v in am.items() if v is not None})
        m = await ctx.call(lambda a: a.projects.add_member(pid, b))
        return ctx.emit(m, f"added {m.user_id} ({m.email}) role={m.role}")
    if cmd == "bulk-update":
        raw = _io.parse_json_value(str(ns.changes), flag="--changes")
        pl = {"changes": raw} if isinstance(raw, list) else raw
        if not isinstance(pl, dict):
            raise _io.CliUsageError("--changes must be a JSON object or array")
        bb = mp.ProjectMembersBulkUpdate.model_validate(pl)
        xs = await ctx.call(lambda a: a.projects.bulk_update_members(pid, bb))
        return ctx.emit_list(xs, _mem_row, "no members")
    uid = _uuid(str(ns.user_id), label="user_id")
    if cmd == "update":
        upd = {k: v for k in ("role", "status", "permissions") if (v := getattr(ns, k)) is not None}
        ub = mp.ProjectMemberUpdate.model_validate(upd)
        m = await ctx.call(lambda a: a.projects.update_member(pid, uid, ub))
        return ctx.emit(m, f"updated {m.user_id} ({m.email}) {m.status.value}")
    ctx.confirm(f"Remove member {uid} from project {pid}?")
    await ctx.call(lambda a: a.projects.remove_member(pid, uid))
    return ctx.emit({"removed": True, "project_id": pid, "user_id": uid}, f"removed {uid}")


def _cell(d: dict[str, Any], key: str) -> str:
    return "" if (v := d.get(key)) is None else str(v)


def _render_catalog(cat: dict[str, Any]) -> None:
    ps, prs = cat.get("permissions"), cat.get("presets")
    rows = [
        f"{_cell(i, 'bit'):>5}  {_cell(i, 'key')}  {_cell(i, 'action')}"
        for i in (ps if isinstance(ps, list) else ())
        if isinstance(i, dict)
    ]
    rows += [
        f"preset {_cell(p, 'key')}: {_cell(p, 'permissions')}"
        for p in (prs if isinstance(prs, list) else ())
        if isinstance(p, dict)
    ]
    print("\n".join(rows))


async def _cmd_catalog(ctx: cli.AdminCliContext) -> int:
    cat = await ctx.call(lambda a: a.projects.permission_catalog())
    return ctx.emit(cat, lambda: _render_catalog(cat))


async def _cmd_api_keys(ctx: cli.AdminCliContext) -> int:
    cmd, ns, pid = ctx.ns.subcmd, ctx.ns, _uuid(str(ctx.ns.project_id), label="project_id")
    if cmd == "list":
        xs = await ctx.call(lambda a: a.projects.list_api_keys(pid))
        return ctx.emit_list(xs, lambda k: f"{k.id}  {k.prefix}  {k.status}  {k.label}", "no keys")
    if cmd == "revoke":
        kid = _uuid(str(ns.key_id), label="key_id")
        ctx.confirm(f"Revoke API key {kid} in project {pid}?")
        await ctx.call(lambda a: a.projects.revoke_api_key(pid, kid))
        return ctx.emit({"revoked": True, "project_id": pid, "key_id": kid}, f"revoked {kid}")
    exp: dict[str, Any] = {}
    if ns.no_expiry or ns.expires_at is not None:
        exp["expires_at"] = None if ns.no_expiry else ns.expires_at
    if cmd == "issue":
        pl: dict[str, Any] = {"label": ns.label, **exp}
        if ns.scope is not None:
            pl["scopes"] = frozenset(ns.scope)
        ib = mp.ProjectApiKeyCreate.model_validate(pl)
        return _emit_issued(ctx.fmt, await ctx.call(lambda a: a.projects.issue_api_key(pid, ib)))
    kid = _uuid(str(ns.key_id), label="key_id")
    if ns.overlap_seconds is not None:
        exp["overlap_seconds"] = ns.overlap_seconds
    rb = mp.ProjectApiKeyRotate.model_validate(exp)
    ctx.confirm(f"Rotate API key {kid} in project {pid}?")
    return _emit_issued(ctx.fmt, await ctx.call(lambda a: a.projects.rotate_api_key(pid, kid, rb)))


def register(sub: Any) -> None:
    ps = cli.add_group(sub, "projects", fn=_cmd_projects, help="Manage projects")
    p_ls = cli.add_cmd(ps, "list", help="List projects")
    for f in ("--system", "--active-only"):
        p_ls.add_argument(f, action="store_true")
    p_cr = cli.add_cmd(ps, "create", "name", help="Create a project")
    p_cr.add_argument("--slug", default=None)
    adm = p_cr.add_mutually_exclusive_group()
    for f in ("--admin-user-id", "--admin-email"):
        adm.add_argument(f, default=None)
    for n in ("archive", "access", "provider-owner", "transfer-owner"):
        p = cli.add_cmd(ps, n, "project_id", help=f"Project {n}")
        if n == "transfer-owner":
            p.add_argument("--user-id", required=True)
    ms = cli.add_group(sub, "members", fn=_cmd_members, help="Manage project memberships")
    cli.add_cmd(ms, "list", "project_id", help="List members")
    p_add = cli.add_cmd(ms, "add", "project_id", help="Add a member")
    who = p_add.add_mutually_exclusive_group(required=True)
    for f in ("--user-id", "--email"):
        who.add_argument(f, default=None)
    p_upd = cli.add_cmd(ms, "update", "project_id", "user_id", help="Update a member")
    p_upd.add_argument("--status", choices=("active", "suspended"), default=None)
    for p, roles in ((p_add, ("project_member", "project_admin")), (p_upd, _MEMBER_ROLES)):
        p.add_argument("--role", choices=roles, default=None)
        p.add_argument("--permissions", type=int, default=None)
    cli.add_cmd(ms, "bulk-update", "project_id").add_argument("--changes", required=True)
    cli.add_cmd(ms, "remove", "project_id", "user_id", help="Remove a member")
    cli.add_cmd(cli.add_group(sub, "permissions", fn=_cmd_catalog, help="Permissions"), "catalog")
    ks = cli.add_group(sub, "api-keys", fn=_cmd_api_keys, help="Manage project API keys")
    cli.add_cmd(ks, "list", "project_id", help="List API keys")
    p_iss = cli.add_cmd(ks, "issue", "project_id", help="Issue an API key")
    p_iss.add_argument("--label", required=True)
    p_iss.add_argument("--scope", action="append", choices=sorted(mp.API_KEY_SCOPES), default=None)
    p_rot = cli.add_cmd(ks, "rotate", "project_id", "key_id", help="Rotate an API key")
    p_rot.add_argument("--overlap-seconds", type=int, default=None)
    for p in (p_iss, p_rot):
        exp = p.add_mutually_exclusive_group()
        exp.add_argument("--expires-at", default=None)
        exp.add_argument("--no-expiry", action="store_true")
    cli.add_cmd(ks, "revoke", "project_id", "key_id", help="Revoke an API key")
