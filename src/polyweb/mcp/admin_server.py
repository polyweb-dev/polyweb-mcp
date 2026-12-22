"""Polyweb Admin MCP server factory, core read tools, and CLI entrypoint."""

import asyncio
import os
import sys
from argparse import ArgumentParser, Namespace
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, fields
from typing import Any, NoReturn

import uvicorn
from mcp.server.fastmcp import FastMCP

from polyweb.configuration.version import current_package_version
from polyweb.infrastructure import client_credentials as creds
from polyweb.mcp import admin_auth as auth
from polyweb.mcp import admin_gateway as gw
from polyweb.mcp import admin_policy as pol
from polyweb.mcp.admin_tools_cache import register_cache_tools
from polyweb.mcp.admin_tools_models import register_models_tools
from polyweb.mcp.admin_tools_ops import register_ops_tools
from polyweb.mcp.admin_tools_projects import register_project_tools
from polyweb.mcp.admin_tools_vault import register_vault_tools
from polyweb.services.admin_client import AdminApiClient
from polyweb.services.api_client import redact_secrets

type ToolRegistrar = Callable[[FastMCP, auth.AdminMcpRuntime, pol.AdminMcpPolicy], None]
type _ReadFn = Callable[[AdminApiClient], Awaitable[Any]]
type _Cli = tuple[int | None, AdminMcpConfig]
_EP = "POLYWEB_ADMIN_MCP_"
DEFAULT_TOOL_REGISTRARS: tuple[ToolRegistrar, ...] = (
    register_project_tools,
    register_vault_tools,
    register_ops_tools,
    register_cache_tools,
    register_models_tools,
)
register_admin_tool = pol.register_admin_tool


class _QuietParser(ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise ValueError("invalid command arguments")


@dataclass(frozen=True)
class AdminMcpConfig(auth.AdminMcpRuntime):
    policy: pol.AdminMcpPolicy = field(default_factory=pol.AdminMcpPolicy)
    stateless_http: bool = False
    host: str = "127.0.0.1"
    tool_registrars: tuple[ToolRegistrar, ...] = DEFAULT_TOOL_REGISTRARS
    tool_mode: pol.AdminToolMode = pol.AdminToolMode.PROGRESSIVE


def create_admin_runtime(config: AdminMcpConfig | None = None) -> auth.AdminMcpRuntime:
    c, cls = config or AdminMcpConfig(), auth.AdminMcpRuntime
    return cls(**{f.name: getattr(c, f.name) for f in fields(cls) if f.init})


def create_admin_server(
    config: AdminMcpConfig | None = None, *, runtime: auth.AdminMcpRuntime | None = None
) -> FastMCP:
    cfg = config or AdminMcpConfig()
    rt = create_admin_runtime(cfg) if runtime is None else runtime
    server = FastMCP("polyweb-admin", host=cfg.host, stateless_http=cfg.stateless_http)
    server._mcp_server.version = current_package_version()
    ts, p, s = pol.AdminToolset, cfg.policy, pol.ToolSafety.READ

    def _add(n: str, t: str, g: pol.AdminToolset, d: str, fn: _ReadFn) -> None:
        @register_admin_tool(server, p, name=n, title=t, toolset=g, safety=s, description=d)
        async def _tool(ctx: auth.McpContext) -> dict[str, Any]:
            async def _run() -> dict[str, Any]:
                async with auth.open_admin_client(ctx, rt) as a:
                    return pol.serialize_result(await fn(a))

            return await pol.translate_admin_call(_run)

    async def _me(a: AdminApiClient) -> dict[str, Any]:
        return {"user": await a.api.whoami(), "access": await a.api.system_access()}

    _add("whoami", "Current Admin Identity", ts.AUTH, "Return account and access.", _me)
    _add("get_system_health", "API System Health", ts.SYSTEM, "Health.", lambda a: a.api.health())
    n_c, t_c = "list_project_permission_catalog", "Project Permission Catalog"
    _add(n_c, t_c, ts.PROJECTS, "Return catalog.", lambda a: a.projects.permission_catalog())
    for registrar in cfg.tool_registrars:
        registrar(server, rt, cfg.policy)
    pol.normalize_server_tools(server)
    if cfg.tool_mode is pol.AdminToolMode.PROGRESSIVE:
        return gw.build_progressive_server(
            server,
            host=cfg.host,
            stateless_http=cfg.stateless_http,
            version=current_package_version(),
        )
    return server


def _b(env: Mapping[str, str], name: str, default: bool = False, on: bool = False) -> bool:
    if on or not (raw := (env.get(name) or "").strip().lower()):
        return on or default
    if raw in {"1", "true", "yes", "0", "false", "no"}:
        return raw in {"1", "true", "yes"}
    raise ValueError(f"invalid boolean value for {name}")


def _opt(raw: Any, env: Mapping[str, str], key: str, default: str | None = None) -> str | None:
    if raw is not None:
        if val := str(raw).strip():
            return val
        raise ValueError(f"--{key} must not be empty")
    return (env.get(f"{_EP}{key.upper()}") or "").strip() or default


def _target(a: Namespace, env: Mapping[str, str], is_http: bool, **kw: Any) -> AdminMcpConfig:
    u, p = (None if x is None else str(x).strip() for x in (a.api_url, a.profile))
    if "" in (u, p):
        raise ValueError("--api-url and --profile must not be empty")
    if is_http:
        if p is not None or (env.get(creds.ENV_PROFILE) or "").strip():
            raise ValueError("--profile is only supported with --transport stdio")
        insec = _b(env, creds.ENV_ALLOW_INSECURE_HTTP, on=bool(a.allow_insecure_http))
        if not (raw := u or (env.get(creds.ENV_API_URL) or "").strip()):
            raise ValueError("--api-url (or POLYWEB_API_URL) is required for streamable-http")
        return AdminMcpConfig(raw, insec, True, environ={}, **kw)
    st = creds.FileCredentialStore(creds.default_config_dir(env))
    opt = bool(a.allow_insecure_http) or None
    t = st.resolve_target(profile_name=p, api_url=u, allow_insecure_http=opt, environ=env)
    if t.api_url is None:
        raise ValueError("no API URL configured; pass --api-url or configure a profile")
    return AdminMcpConfig(t.api_url, t.allow_insecure_http, False, t.profile_name, st, env, **kw)


def _cli_cfg(argv: Sequence[str] | None, env: Mapping[str, str]) -> _Cli:
    ap = _QuietParser(
        prog="polyweb-admin-mcp",
        description="Polyweb control-plane MCP server.",
        allow_abbrev=False,
    )
    opts = (
        ("--transport", "Transport: stdio (default) or streamable-http"),
        ("--host", "Bind host for streamable-http (default: 127.0.0.1)"),
        ("--port", "Bind port for streamable-http (1-65535)"),
        ("--api-url", "Polyweb REST API base URL"),
        ("--profile", "Credential profile name (stdio only)"),
        ("--toolsets", "Comma-separated admin toolset allowlist"),
        ("--mode", "Tool surface: progressive (default) or direct"),
    )
    for flag, h in opts:
        ap.add_argument(flag, help=h)
    flags = (
        ("--stateless", "Stateless HTTP session mode"),
        ("--read-only", "Expose only read-only admin actions"),
        ("--no-destructive", "Hide destructive actions"),
        ("--allow-secret-writes", "Enable secret-writing actions"),
        ("--allow-insecure-http", "Allow plain http:// outside loopback"),
    )
    for flag, h in flags:
        ap.add_argument(flag, action="store_true", help=h)
    a = ap.parse_args(argv)
    if (tx := _opt(a.transport, env, "transport", "stdio")) not in {"stdio", "streamable-http"}:
        raise ValueError("transport must be 'stdio' or 'streamable-http'")
    is_http, host = tx == "streamable-http", _opt(a.host, env, "host", "127.0.0.1") or ""
    rp = _opt(a.port, env, "port")
    port = (int(rp) if rp.isascii() and rp.isdigit() else 0) if rp is not None else None
    if (is_http and port is None) or (port is not None and not (1 <= port <= 65535)):
        raise ValueError("--port must be an integer between 1 and 65535")
    ts_raw = str(a.toolsets) if a.toolsets is not None else env.get(f"{_EP}TOOLSETS")
    mode = pol.parse_tool_mode(_opt(a.mode, env, "mode"))
    ks = ("read_only", "allow_secret_writes", "stateless")
    ro, sw, st = (_b(env, f"{_EP}{k.upper()}", on=bool(getattr(a, k))) for k in ks)
    ad = not bool(a.no_destructive) and _b(env, f"{_EP}ALLOW_DESTRUCTIVE", default=True)
    p = pol.AdminMcpPolicy(ro, pol.parse_toolsets(ts_raw), ad, sw)
    return port, _target(a, env, is_http, policy=p, stateless_http=st, host=host, tool_mode=mode)


def main(argv: Sequence[str] | None = None) -> None:
    try:
        port, cfg = _cli_cfg(argv, os.environ)
        server = create_admin_server(cfg, runtime=(rt := create_admin_runtime(cfg)))
    except (ValueError, creds.CredentialStoreError) as exc:
        sys.stderr.write(f"polyweb-admin-mcp: {redact_secrets(str(exc))}\n")
        raise SystemExit(2) from None
    if not cfg.http_only or port is None:
        return asyncio.run(server.run_stdio_async())
    server.settings.port = port
    app, lvl = auth.build_admin_http_app(server, rt), server.settings.log_level.lower()
    uv = uvicorn.Config(app, host=cfg.host, port=port, log_level=lvl)
    asyncio.run(uvicorn.Server(uv).serve())
