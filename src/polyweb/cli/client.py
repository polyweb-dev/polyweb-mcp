"""Polyweb execution (data-plane) CLI for search, fetch, health, and client config."""

import argparse
import asyncio
import os
import re
import sys
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx
from pydantic import BaseModel, SecretStr, ValidationError

from polyweb.cli import _io
from polyweb.infrastructure import client_credentials as creds
from polyweb.models import client as mclient
from polyweb.models import contracts as mc
from polyweb.services.api_client import PolywebApiClient, PolywebClientError

type _Ns = argparse.Namespace
type _Store = creds.FileCredentialStore
type _Fmt = _io.OutputFormat
type _Tx = httpx.AsyncBaseTransport | None
_ROUTING = ("auto", "prefer", "require", "fanout")
_S_FIELDS = ("query", "limit", "mode", "language", "country_code", "extra_bundles", "fanout")
_F_FIELDS = ("url", "max_chars", "pdf_pages", "json_extract", "enhanced", "zero_data_retention")
_PROFILE_RE = re.compile(mclient.PROFILE_NAME_PATTERN.removesuffix("$") + r"\Z")


def _add_exec_flags(p: argparse.ArgumentParser) -> None:
    _io.add_common_client_flags(p, suppress_defaults=True)
    p.add_argument("--routing-mode", choices=_ROUTING, default="auto")
    p.add_argument("--cache-mode", choices=("auto", "live", "cached"), default="auto")
    p.add_argument("--provider", action="append", default=None)
    p.add_argument("--no-fallback", action="store_true")
    h = "Relative request deadline (ms from now)"
    p.add_argument("--deadline-ms", type=_io.positive_int, default=None, help=h)
    for f in ("--binding-id", "--provider-options", "--project"):
        p.add_argument(f, default=None)


def _build_parser() -> _io.SecretSafeParser:
    parser = _io.SecretSafeParser(prog="polyweb", description="Polyweb search and fetch CLI.")
    _io.add_common_client_flags(parser)
    sub = parser.add_subparsers(dest="command", required=True)
    ps = sub.add_parser("search", help="Search the web via Polyweb")
    _add_exec_flags(ps)
    ps.add_argument("query")
    ps.add_argument("--mode", choices=("turbo", "fast", "basic", "advanced"), default=None)
    ps.add_argument("--domain", action="append", default=None)
    ps.add_argument("--fanout", action="store_true")
    for f in ("--limit", "--extra-bundles"):
        ps.add_argument(f, type=int, default=None)
    ps.add_argument("--language", default=None)
    ps.add_argument("--country", dest="country_code", default=None)
    pf = sub.add_parser("fetch", help="Fetch a web document via Polyweb")
    _add_exec_flags(pf)
    pf.add_argument("url")
    for f in ("--max-chars", "--pdf-pages"):
        pf.add_argument(f, type=int, default=None)
    for f in ("--json-extract", "--enhanced", "--zero-data-retention", "--raw"):
        pf.add_argument(f, action="store_true")
    ph = sub.add_parser("health", help="Check Polyweb API health")
    _io.add_common_client_flags(ph, suppress_defaults=True)
    ph.add_argument("--ready", action="store_true")
    pc = sub.add_parser("config", help="Manage client profiles and API keys")
    _io.add_common_client_flags(pc, suppress_defaults=True)
    csub = pc.add_subparsers(dest="config_command", required=True)
    for name in ("set", "set-api-key", "clear-api-key", "show", "profiles", "use"):
        cp = csub.add_parser(name)
        _io.add_common_client_flags(cp, suppress_defaults=True)
        if name == "set":
            cp.add_argument("--default-project", default=None)
            cp.add_argument("--activate", action="store_true")
        elif name == "set-api-key":
            cp.add_argument("--api-key-stdin", action="store_true")
        elif name == "use":
            cp.add_argument("target_profile")
    return parser


def _emit(fmt: _Fmt, data: Any, render_text: Callable[[], None]) -> int:
    render_text() if fmt == "text" else _io.emit_json(data, compact=fmt == "compact")
    return _io.ExitCode.OK


def _valid_profile(name: str) -> str:
    if not _PROFILE_RE.match(name):
        raise _io.CliUsageError("invalid profile name")
    return name


def _checked_profile(ns: _Ns) -> str | None:
    return None if ns.profile is None else _valid_profile(str(ns.profile))


def _target_profile_name(ns: _Ns, store: _Store) -> str:
    env_p = (os.environ.get(creds.ENV_PROFILE) or "").strip()
    return _checked_profile(ns) or _valid_profile(env_p or store.active_profile_name())


def _validate_api_key(raw: str) -> SecretStr:
    prefix = creds.PROJECT_API_KEY_PREFIX
    bad_ch = any(c.isspace() or ord(c) < 33 or ord(c) == 127 for c in raw)
    if not (raw.startswith(prefix) and len(raw) > len(prefix) and raw.isascii() and not bad_ch):
        raise _io.CliUsageError("API key must be a valid ASCII 'fs_live_*' token")
    return SecretStr(raw)


def _build_req[M: BaseModel](
    ns: _Ns, pid: UUID | None, cls: type[M], fields: Sequence[str], **extra: Any
) -> M:
    ps, fb, bid = tuple(ns.provider or ()), not ns.no_fallback, ns.binding_id
    rd = {"mode": ns.routing_mode, "providers": ps, "allow_fallback": fb, "binding_id": bid}
    rp = mc.RoutingPreference.model_validate(rd)
    body: dict[str, Any] = {"project_id": pid, "routing": rp, "cache_mode": ns.cache_mode, **extra}
    for key in fields:
        if (val := getattr(ns, key)) is not None:
            body[key] = val
    if ns.provider_options is not None:
        body["providerOptions"] = _io.parse_json_arg(ns.provider_options, flag="--provider-options")
    return cls.model_validate(body)


def _next_cursor(meta: dict[str, Any] | None) -> str | None:
    raw = meta.get("next_cursor") if isinstance(meta, dict) else None
    return raw if isinstance(raw, str) and raw else None


def _print_search(resp: mc.SearchResponse) -> None:
    tot = f" total={resp.total_results}" if resp.total_results is not None else ""
    c = f" cache={resp.cache.tier.value}" if resp.cache is not None else ""
    print(f"provider={resp.provider} results={len(resp.results)}{tot}{c}")
    for i, item in enumerate(resp.results, 1):
        snip = f"\n    {' '.join(item.snippet.split())}" if item.snippet.strip() else ""
        print(f"[{i}] {' '.join(item.title.split())}\n    {item.url}{snip}")
    if cur := _next_cursor(resp.provider_metadata):
        print(f"next_cursor: {cur}")


def _print_fetch(resp: mc.FetchResponse) -> None:
    d, c = resp.document, resp.cache.tier.value if resp.cache else None
    rows = (("title", d.title), ("url", d.url), ("provider", resp.provider))
    nc = _next_cursor(resp.provider_metadata)
    extra = (("content_type", d.content_type), ("cache", c), ("next_cursor", nc))
    print("\n".join(f"{k}: {v}" for k, v in (*rows, *extra) if v) + f"\n\n{d.content}")


def _resolve_target(ns: _Ns, store: _Store) -> creds.ResolvedClientTarget:
    return store.resolve_target(
        profile_name=_checked_profile(ns),
        api_url=ns.api_url,
        allow_insecure_http=ns.allow_insecure_http,
        project_id=getattr(ns, "project", None),
    )


async def _cmd_api(ns: _Ns, store: _Store, fmt: _Fmt, transport: _Tx) -> int:
    t = _resolve_target(ns, store)
    if t.api_url is None:
        raise _io.CliUsageError("no API URL configured; pass --api-url or run 'polyweb config set'")
    rel_dl = getattr(ns, "deadline_ms", None)
    deadline_ms = int(time.time() * 1000) + rel_dl if rel_dl is not None else None
    async with PolywebApiClient(
        t.api_url,
        credential_store=store,
        profile_name=t.profile_name,
        prefer_api_key=True,
        allow_insecure_http=t.allow_insecure_http,
        timeout=ns.timeout,
        transport=transport,
    ) as api:
        if ns.command == "search":
            doms = tuple(ns.domain or ())
            req = _build_req(ns, t.project_id, mc.SearchRequest, _S_FIELDS, domains=doms)
            resp = await api.search(req, deadline_ms=deadline_ms)
            return _emit(fmt, resp, lambda: _print_search(resp))
        if ns.command == "fetch":
            freq = _build_req(ns, t.project_id, mc.FetchRequest, _F_FIELDS)
            fresp = await api.fetch(freq, deadline_ms=deadline_ms)
            if ns.raw:
                sys.stdout.write(fresp.document.content)
                return _io.ExitCode.OK
            return _emit(fmt, fresp, lambda: _print_fetch(fresp))
        data = await (api.ready() if ns.ready else api.health())
        return _emit(fmt, data, lambda: print("\n".join(f"{k}: {v}" for k, v in data.items())))


def _cmd_config_key(ns: _Ns, store: _Store, fmt: _Fmt) -> int:
    name, setting = _target_profile_name(ns, store), ns.config_command == "set-api-key"
    key: SecretStr | None = None
    if setting:
        key = _validate_api_key(
            _io.read_secret_input(label="Project API key", from_stdin=ns.api_key_stdin)
        )
    with store.refresh_lock(name):
        ex, now = store.load_session(name), datetime.now(UTC)
        if setting or (ex and (ex.access_token or ex.refresh_token)):
            base = ex or mclient.StoredSession()
            store.save_session(name, base.model_copy(update={"api_key": key, "updated_at": now}))
        elif ex:
            store.clear_session(name, clear_api_key=True)
    msg = f"{'saved' if setting else 'cleared'} API key for '{name}'"
    return _emit(fmt, {"profile": name, "has_api_key": setting}, lambda: print(msg))


def _cmd_config_show(ns: _Ns, store: _Store, fmt: _Fmt) -> int:
    t = _resolve_target(ns, store)
    s, act = store.load_session(t.profile_name), t.profile_name == store.active_profile_name()
    has_key = bool(t.env_api_key or (s and s.api_key))
    has_sess = bool(t.env_admin_token or (s and (s.access_token or s.refresh_token)))
    pid = str(t.project_id) if t.project_id else None
    info: dict[str, Any] = {"profile": t.profile_name, "active": act, "api_url": t.api_url}
    info |= {"default_project_id": pid, "allow_insecure_http": t.allow_insecure_http}
    info |= {"configured": t.profile is not None, "has_api_key": has_key, "has_session": has_sess}
    rows = [f"profile: {t.profile_name}{' (active)' if act else ''}"]
    for k in ("api_url", "default_project_id", "allow_insecure_http", "has_api_key", "has_session"):
        v = info[k]
        rows.append(f"{k}: {str(v).lower() if isinstance(v, bool) else v or '(unset)'}")
    return _emit(fmt, info, lambda: print("\n".join(rows)))


def _cmd_config(ns: _Ns, store: _Store, fmt: _Fmt) -> int:
    sub = ns.config_command
    if sub == "set":
        if not ns.api_url:
            raise _io.CliUsageError("--api-url is required")
        pid = UUID(ns.default_project) if ns.default_project else None
        name, insec = _target_profile_name(ns, store), bool(ns.allow_insecure_http)
        cfg = mclient.ProfileConfig(
            name=name, api_url=ns.api_url, default_project_id=pid, allow_insecure_http=insec
        )
        saved = store.upsert_profile(cfg, activate=ns.activate)
        act = store.active_profile_name() == saved.name
        msg = f"saved profile '{saved.name}' ({saved.api_url}){' [active]' if act else ''}"
        return _emit(fmt, {"active": act, "profile": saved}, lambda: print(msg))
    if sub in {"set-api-key", "clear-api-key"}:
        return _cmd_config_key(ns, store, fmt)
    if sub == "show":
        return _cmd_config_show(ns, store, fmt)
    if sub == "profiles":
        act, profs = store.active_profile_name(), store.list_profiles()
        lines = [f"{'*' if p.name == act else ' '} {p.name}  {p.api_url}" for p in profs]
        text = "\n".join(lines) if lines else "no profiles configured"
        return _emit(fmt, {"active_profile": act, "profiles": profs}, lambda: print(text))
    if store.get_profile(ns.target_profile) is None:
        raise _io.CliUsageError(
            f"profile {ns.target_profile!r} does not exist", code=mclient.ClientErrorCode.NOT_FOUND
        )
    store.set_active_profile(ns.target_profile)
    act = store.active_profile_name()
    return _emit(fmt, {"active_profile": act}, lambda: print(f"active profile: {act}"))


async def _run(
    argv: Sequence[str] | None = None, *, store: _Store | None = None, transport: _Tx = None
) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    fmt = _io.sniff_output_format(raw)
    try:
        _io.reject_secret_flags(raw)
        ns = _build_parser().parse_args(raw)
        fmt = _io.resolve_output_format(ns.output)
        s = store if store is not None else creds.FileCredentialStore()
        if ns.command == "config":
            return _cmd_config(ns, s, fmt)
        return await _cmd_api(ns, s, fmt, transport)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else (0 if exc.code is None else 1)
    except (_io.CliUsageError, PolywebClientError) as exc:
        return _io.emit_error(exc, output_format=fmt)
    except ValidationError as exc:
        parts = [f"{'.'.join(map(str, e['loc']))}: {e['msg']}".lstrip(": ") for e in exc.errors()]
        msg = "; ".join(parts) or "invalid request"
        return _io.emit_error(_io.CliUsageError(msg), output_format=fmt)
    except (creds.CredentialStoreError, ValueError, OSError) as exc:
        return _io.emit_error(_io.CliUsageError(str(exc)), output_format=fmt)


def main(argv: Sequence[str] | None = None) -> None:
    raise SystemExit(asyncio.run(_run(argv)))


__all__ = ["_run", "main"]
