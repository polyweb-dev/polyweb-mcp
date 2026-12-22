"""Polyweb control-plane (admin) CLI core entrypoint, context, and parser wiring."""

import argparse
import asyncio
import re
import sys
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Final, Never

import httpx
from pydantic import ValidationError

from polyweb.cli import _io, admin_describe
from polyweb.infrastructure import client_credentials as creds
from polyweb.models import client as mclient
from polyweb.services import admin_client as ac
from polyweb.services import api_client as apic

_PROFILE_RE: Final = re.compile(mclient.PROFILE_NAME_PATTERN.removesuffix("$") + r"\Z")
_NO_URL = "no API URL configured; pass --api-url or run 'polyweb-admin auth login --api-url ...'"
type _Store = creds.FileCredentialStore
type _Tx = httpx.AsyncBaseTransport | None
type AdminHandler = Callable[[AdminCliContext], Awaitable[int]]


def valid_profile(name: str) -> str:
    if not _PROFILE_RE.match(name):
        raise _io.CliUsageError("invalid profile name")
    return name


def add_admin_flags(p: argparse.ArgumentParser, *, suppress_defaults: bool = False) -> None:
    _io.add_common_client_flags(p, suppress_defaults=suppress_defaults)
    d: Any = argparse.SUPPRESS if suppress_defaults else False
    p.add_argument("-y", "--yes", action="store_true", default=d)
    p.add_argument("--schema", action="store_true", default=d, help="Print compact JSON schema")


def add_cmd(
    sub: Any, name: str, *pos: str, fn: AdminHandler | None = None, help: str = ""
) -> argparse.ArgumentParser:
    p: argparse.ArgumentParser = sub.add_parser(name, help=help)
    add_admin_flags(p, suppress_defaults=True)
    for arg in pos:
        p.add_argument(arg)
    if fn is not None:
        p.set_defaults(_handler=fn)
    return p


def add_group(sub: Any, name: str, *, fn: AdminHandler | None = None, help: str = "") -> Any:
    return add_cmd(sub, name, fn=fn, help=help).add_subparsers(dest="subcmd", required=True)


def emit(fmt: _io.OutputFormat, data: Any, render_text: Callable[[], None] | str) -> int:
    fn = (lambda: print(render_text)) if isinstance(render_text, str) else render_text
    fn() if fmt == "text" else _io.emit_json(data, compact=fmt == "compact")
    return _io.ExitCode.OK


@dataclass(frozen=True)
class AdminCliContext:
    ns: argparse.Namespace
    store: _Store
    fmt: _io.OutputFormat
    transport: _Tx
    yes: bool

    def require_target(self) -> tuple[creds.ResolvedClientTarget, str]:
        p = None if self.ns.profile is None else valid_profile(str(self.ns.profile))
        u = None if self.ns.api_url is None else str(self.ns.api_url).strip()
        if u == "":
            raise _io.CliUsageError("--api-url must not be empty")
        insec = self.ns.allow_insecure_http
        t = self.store.resolve_target(profile_name=p, api_url=u, allow_insecure_http=insec)
        if t.api_url is None:
            raise _io.CliUsageError(_NO_URL)
        return t, t.api_url

    @asynccontextmanager
    async def open_client(self, *, env_auth: bool = True) -> AsyncGenerator[ac.AdminApiClient]:
        t, url = self.require_target()
        kw: dict[str, Any] = {"credential_store": self.store, "profile_name": t.profile_name}
        kw |= {"prefer_api_key": False, "allow_insecure_http": t.allow_insecure_http}
        kw |= {"timeout": self.ns.timeout, "transport": self.transport}
        kw["environ"] = None if env_auth else {}
        async with ac.AdminApiClient(apic.PolywebApiClient(url, **kw)) as client:
            yield client

    async def call[T](self, fn: Callable[[ac.AdminApiClient], Awaitable[T]]) -> T:
        async with self.open_client() as adm:
            return await fn(adm)

    def confirm(self, prompt: str) -> None:
        _io.require_confirmation(prompt, yes=self.yes)

    def emit(self, data: Any, text: Callable[[], None] | str) -> int:
        return emit(self.fmt, data, text)

    def emit_list[T](self, items: list[T], row: Callable[[T], str], empty: str) -> int:
        return emit(self.fmt, items, lambda: print("\n".join(row(x) for x in items) or empty))


class _AdminParser(_io.SecretSafeParser):
    def error(self, message: str) -> Never:
        if message.startswith("the following arguments are required:"):
            raise _io.CliUsageError(message)
        if "expected one argument" in message or "not allowed with argument" in message:
            raise _io.CliUsageError(message)
        if "invalid choice:" in message and "(choose from" in message:
            head, tail = message.split("invalid choice:", 1)
            choices = tail[tail.rindex("(choose from") :]
            raise _io.CliUsageError(f"{head}invalid choice {choices}")
        raise _io.CliUsageError("invalid command arguments")


def _resolve_admin_format(explicit: str | None) -> _io.OutputFormat:
    if explicit is not None:
        return _io.resolve_output_format(explicit)
    return "text" if _io.resolve_output_format(None) == "text" else "compact"


def _sniff_admin_format(raw: Sequence[str]) -> _io.OutputFormat:
    pre = raw[: raw.index("--")] if "--" in raw else raw
    has_explicit = any(
        t in {"--json", "--compact", "--output"} or t.startswith("--output=") for t in pre
    )
    return _io.sniff_output_format(raw) if has_explicit else _resolve_admin_format(None)


async def _cmd_describe(ctx: AdminCliContext) -> int:
    path = [str(p) for p in (ctx.ns.path or ())]
    data = admin_describe.describe_commands(
        _build_parser(),
        path,
        query=ctx.ns.query,
        include_schema=bool(ctx.ns.include_schema or ctx.ns.schema),
    )
    if ctx.fmt == "text":
        _io.emit_json(data, compact=False)
        return _io.ExitCode.OK
    return ctx.emit(data, "")


def _build_parser() -> _io.SecretSafeParser:
    from polyweb.cli import (
        admin_auth,
        admin_cache,
        admin_models,
        admin_ops,
        admin_projects,
        admin_providers,
        admin_vault,
    )

    p = _AdminParser(
        prog="polyweb-admin",
        description="Polyweb control-plane CLI. Global flags apply to any subcommand.",
    )
    add_admin_flags(p)
    sub = p.add_subparsers(dest="group", required=True)
    p_desc = add_cmd(
        sub, "describe", fn=_cmd_describe, help="Inspect command catalog or JSON --body schema"
    )
    p_desc.add_argument("path", nargs="*", help="Command path (e.g. settings system-set)")
    p_desc.add_argument("--query", default=None, help="Filter commands by keyword")
    p_desc.add_argument("--include-schema", action="store_true", help="Include body schemas")
    mods = (
        admin_auth,
        admin_projects,
        admin_vault,
        admin_providers,
        admin_ops,
        admin_cache,
        admin_models,
    )
    for mod in mods:
        mod.register(sub)
    admin_describe.tidy_parser_help(p)
    return p


async def _run(
    argv: Sequence[str] | None = None, *, store: _Store | None = None, transport: _Tx = None
) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    fmt = _sniff_admin_format(raw)
    try:
        _io.reject_secret_flags(raw)
        parser = _build_parser()
        if (schema_path := admin_describe.extract_schema_path(parser, raw)) is not None:
            data = admin_describe.describe_commands(parser, schema_path)
            _io.emit_json(data, compact=fmt == "compact")
            return _io.ExitCode.OK
        ns = parser.parse_args(raw)
        fmt = _resolve_admin_format(ns.output)
        s = creds.FileCredentialStore() if store is None else store
        handler: AdminHandler = ns._handler
        return await handler(AdminCliContext(ns, s, fmt, transport, bool(ns.yes)))
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else (0 if exc.code is None else 1)
    except (_io.CliUsageError, apic.PolywebClientError) as exc:
        return _io.emit_error(exc, output_format=fmt)
    except ValidationError as exc:
        ps = [f"{'.'.join(map(str, e['loc']))}: {e['msg']}".lstrip(": ") for e in exc.errors()]
        return _io.emit_error(_io.CliUsageError("; ".join(ps) or "invalid"), output_format=fmt)
    except (creds.CredentialStoreError, ValueError, OSError) as exc:
        return _io.emit_error(_io.CliUsageError(str(exc)), output_format=fmt)


def main(argv: Sequence[str] | None = None) -> None:
    raise SystemExit(asyncio.run(_run(argv)))
