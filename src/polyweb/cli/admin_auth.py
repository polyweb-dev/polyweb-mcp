"""Admin CLI authentication and profile management commands (``polyweb-admin auth``)."""

import argparse
import os
from typing import Any

from polyweb.cli import _io
from polyweb.cli import admin as cli
from polyweb.infrastructure import client_credentials as creds
from polyweb.models import client as mclient
from polyweb.services.api_client import PolywebClientError


def _read_password(ns: argparse.Namespace) -> str:
    if ns.password_stdin and ns.password_env is not None:
        raise _io.CliUsageError("cannot combine --password-stdin and --password-env")
    ev = None if ns.password_env is None else str(ns.password_env).strip()
    if ns.password_env is not None and (not ev or ev not in os.environ):
        raise _io.CliUsageError("password environment variable is missing or unset")
    kw = {"from_stdin": bool(ns.password_stdin), "env_var": ev, "allow_prompt": ev is None}
    return _io.read_secret_input(label="Password", strip_whitespace=False, **kw)


def _auth_src(t: creds.ResolvedClientTarget, s: mclient.StoredSession | None) -> mclient.AuthSource:
    if t.env_admin_token is not None:
        return "env_token"
    return "profile_session" if (s and (s.access_token or s.refresh_token)) else "none"


def _status_text(s: mclient.AuthStatusSummary) -> str:
    a, r = str(s.authenticated).lower(), str(s.has_refresh_token).lower()
    rows = [f"profile: {s.profile}\napi_url: {s.api_url}\nauthenticated: {a}"]
    rows.append(f"auth_source: {s.auth_source}\nhas_refresh_token: {r}")
    if s.user:
        rows.append(f"user: {s.user.email} ({s.user.id})")
    if sa := s.system_access:
        ps = ", ".join(sa.permissions) or "(none)"
        rows.append(f"rollout_state: {sa.rollout_state.value}\nsystem_permissions: {ps}")
    return "\n".join(rows)


def _sync_profile(ctx: cli.AdminCliContext, t: creds.ResolvedClientTarget, url: str) -> None:
    ns = ctx.ns
    with ctx.store.refresh_lock(t.profile_name):
        ex = ctx.store.get_profile(t.profile_name)
        origin_changed = ex is not None and ex.api_url != url
        changed = ex is None or origin_changed
        if origin_changed and (cur := ctx.store.load_session(t.profile_name)) and cur.api_key:
            ctx.store.save_session(t.profile_name, cur.model_copy(update={"api_key": None}))
        if not (changed or ns.allow_insecure_http is not None or ns.activate):
            return
        insec = (
            ex.allow_insecure_http
            if ex is not None and not changed and ns.allow_insecure_http is None
            else (
                t.allow_insecure_http
                and (ns.allow_insecure_http is not None or url.startswith("http://"))
            )
        )
        pid = None if (changed or ex is None) else ex.default_project_id
        c: dict[str, Any] = {
            "name": t.profile_name,
            "api_url": url,
            "default_project_id": pid,
            "allow_insecure_http": insec,
        }
        ctx.store.upsert_profile(mclient.ProfileConfig.model_validate(c), activate=ns.activate)


async def _cmd_login(ctx: cli.AdminCliContext) -> int:
    if not (email := str(ctx.ns.email).strip()):
        raise _io.CliUsageError("--email must not be empty")
    t, url = ctx.require_target()
    pw = _read_password(ctx.ns)
    async with ctx.open_client(env_auth=False) as adm:
        try:
            pair = await adm.api.login(email, pw, persist=True)
        except PolywebClientError as exc:
            if exc.payload.status_code == 400 and exc.payload.detail == "LOGIN_BAD_CREDENTIALS":
                p = exc.payload.model_copy(update={"code": mclient.ClientErrorCode.UNAUTHENTICATED})
                raise PolywebClientError(p) from None
            raise
        _sync_profile(ctx, t, url)
        user, acc = await adm.api.whoami(), await adm.api.system_access()
    n = len(acc.permissions)
    d: dict[str, Any] = {"profile": t.profile_name, "api_url": url, "authenticated": True}
    d |= {"user": user, "system_access": acc, "permissions_count": n}
    d |= {"expires_in": pair.expires_in, "refresh_expires_in": pair.refresh_expires_in}
    return ctx.emit(d, f"logged in as {user.email} (profile={t.profile_name}, perms={n})")


async def _cmd_session(ctx: cli.AdminCliContext) -> int:
    t, _ = ctx.require_target()
    async with ctx.open_client() as adm:
        if ctx.ns.subcmd == "logout":
            await adm.api.logout(clear_local=True)
            return ctx.emit({"logged_out": True, "profile": t.profile_name}, "logged out")
        pair = await adm.api.refresh()
    ref: dict[str, Any] = {"profile": t.profile_name, "token_type": pair.token_type}
    ref |= {"expires_in": pair.expires_in, "refresh_expires_in": pair.refresh_expires_in}
    return ctx.emit(ref, f"refreshed '{t.profile_name}' (expires={pair.expires_in}s)")


async def _cmd_status(ctx: cli.AdminCliContext) -> int:
    t, url = ctx.require_target()
    sess = ctx.store.load_session(t.profile_name)
    src, user, acc, authed = _auth_src(t, sess), None, None, False
    if src != "none":
        try:
            async with ctx.open_client() as adm:
                user, acc = await adm.api.whoami(), await adm.api.system_access()
            authed = True
        except PolywebClientError as exc:
            is_401 = (
                exc.payload.code is mclient.ClientErrorCode.UNAUTHENTICATED
                and exc.payload.status_code == 401
            )
            if not is_401:
                raise
        sess = ctx.store.load_session(t.profile_name)
    info: dict[str, Any] = {"profile": t.profile_name, "api_url": url, "authenticated": authed}
    info |= {"auth_source": src if authed else _auth_src(t, sess), "user": user}
    info |= {"has_refresh_token": bool(sess and sess.refresh_token), "system_access": acc}
    info["has_api_key"] = bool(t.env_api_key or (sess and sess.api_key))
    s = mclient.AuthStatusSummary.model_validate(info)
    return ctx.emit(s, _status_text(s))


async def _cmd_profiles(ctx: cli.AdminCliContext) -> int:
    sub, st, nf = ctx.ns.subcmd, ctx.store, mclient.ClientErrorCode.NOT_FOUND
    if sub == "profiles":
        act, ps = st.active_profile_name(), st.list_profiles()
        txt = "\n".join(f"{'*' if p.name == act else ' '} {p.name}  {p.api_url}" for p in ps)
        return ctx.emit({"active_profile": act, "profiles": ps}, txt or "no profiles configured")
    name = cli.valid_profile(str(ctx.ns.target_profile))
    if sub == "use" and st.get_profile(name) is not None:
        st.set_active_profile(name)
        return ctx.emit({"active_profile": name}, f"active profile: {name}")
    if sub == "delete":
        ctx.confirm(f"Delete profile '{name}'?")
        if st.delete_profile(name):
            d = {"deleted": True, "profile": name, "active_profile": st.active_profile_name()}
            return ctx.emit(d, f"deleted profile '{name}'")
    raise _io.CliUsageError(f"profile {name!r} does not exist", code=nf)


def register(sub: Any) -> None:
    asub = cli.add_group(sub, "auth", fn=_cmd_profiles, help="Authenticate and manage profiles")
    p_in = cli.add_cmd(asub, "login", fn=_cmd_login, help="Log in with email and password")
    p_in.add_argument("--email", required=True)
    p_in.add_argument("--password-env", default=None)
    for flag in ("--password-stdin", "--activate"):
        p_in.add_argument(flag, action="store_true")
    for name, fn in (("logout", _cmd_session), ("refresh", _cmd_session), ("status", _cmd_status)):
        cli.add_cmd(asub, name, fn=fn, help=f"Auth {name}")
    cli.add_cmd(asub, "profiles", help="List profiles")
    for name in ("use", "delete"):
        cli.add_cmd(asub, name, "target_profile", help=f"Auth {name}")
