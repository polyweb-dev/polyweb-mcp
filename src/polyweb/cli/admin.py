"""Polyweb control-plane (admin) CLI core entrypoint, context, and parser wiring."""

import argparse
import asyncio
import re
import sys
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Final

import httpx
from pydantic import ValidationError

from polyweb.cli import _io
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

    p = _io.SecretSafeParser(prog="polyweb-admin", description="Polyweb control-plane CLI.")
    add_admin_flags(p)
    sub = p.add_subparsers(dest="group", required=True)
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
    return p


async def _run(
    argv: Sequence[str] | None = None, *, store: _Store | None = None, transport: _Tx = None
) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    fmt = _io.sniff_output_format(raw)
    try:
        _io.reject_secret_flags(raw)
        ns = _build_parser().parse_args(raw)
        fmt = _io.resolve_output_format(ns.output)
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
