"""Polyweb execution (data-plane) CLI for search, fetch, discovery, replay, health, and config."""

import argparse
import asyncio
import os
import re
import sys
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any, Never, cast
from uuid import UUID

import httpx
from pydantic import BaseModel, SecretStr, ValidationError

from polyweb.cli import _io
from polyweb.infrastructure import client_credentials as creds
from polyweb.models import client as mclient
from polyweb.models import contracts as mc
from polyweb.models import result_replay as rr_m
from polyweb.services import provider_options_catalog as po_catalog
from polyweb.services import provider_options_hints as po_hints
from polyweb.services.api_client import PolywebApiClient, PolywebClientError, redact_secrets

type _Ns = argparse.Namespace
type _Store = creds.FileCredentialStore
type _Fmt = _io.OutputFormat
type _Tx = httpx.AsyncBaseTransport | None
_ROUTING = ("auto", "prefer", "require", "fanout")
_S_FIELDS = (
    "query",
    "limit",
    "mode",
    "language",
    "country_code",
    "extra_bundles",
    "fanout",
    "max_chars_per_result",
    "max_chars_total",
)
_F_FIELDS = ("url", "max_chars", "pdf_pages", "json_extract", "enhanced", "zero_data_retention")
_PROFILE_RE = re.compile(mclient.PROFILE_NAME_PATTERN.removesuffix("$") + r"\Z")
_FLAG_ASSIGN_RE = re.compile(r"(--?[A-Za-z0-9_-]+)=\S+")
_QUOTED_SECRET_RE = re.compile(r"invalid \S+ value: '[^']*'")
_INVALID_CHOICE_RE = re.compile(r"invalid choice: '[^']*'")
_UNRECOGNIZED_RE = re.compile(r"(unrecognized arguments: )(.+)$")


def _scrub_unrecognized(match: re.Match[str]) -> str:
    prefix, tail = str(match.group(1)), str(match.group(2))
    safe = [
        _FLAG_ASSIGN_RE.sub(r"\1=<redacted>", tok) if tok.startswith("-") else "<arg>"
        for tok in tail.split()
    ]
    return f"{prefix}{' '.join(safe)}"


class _ClientParser(_io.SecretSafeParser):
    """Secret-safe parser that preserves actionable flag/choice diagnostics."""

    def error(self, message: str) -> Never:
        cleaned = _FLAG_ASSIGN_RE.sub(r"\1=<redacted>", message)
        cleaned = _QUOTED_SECRET_RE.sub("invalid argument value", cleaned)
        cleaned = _INVALID_CHOICE_RE.sub("invalid choice", cleaned)
        cleaned = _UNRECOGNIZED_RE.sub(_scrub_unrecognized, cleaned)
        cleaned = redact_secrets(cleaned).strip()
        if not cleaned:
            cleaned = "invalid command arguments"
        raise _io.CliUsageError(f"{cleaned} (run '{self.prog} --help')")


def _parse_with_command_hint(parser: _ClientParser, argv: Sequence[str]) -> _Ns:
    try:
        return parser.parse_args(argv)
    except _io.CliUsageError as exc:
        subcmds = ("search", "fetch", "options", "result", "health", "config")
        cmd = next((tok for tok in argv if tok in subcmds), None)
        detail = exc.payload.detail
        if cmd is not None and "(run 'polyweb --help')" in detail:
            detail = detail.replace("(run 'polyweb --help')", f"(run 'polyweb {cmd} --help')")
            raise _io.CliUsageError(detail, code=exc.payload.code) from None
        raise


def _add_output_and_client_flags(
    p: argparse.ArgumentParser, *, suppress_defaults: bool = False
) -> None:
    grp = p.add_argument_group("Output & client")
    grp.add_argument(
        "--text",
        dest="output",
        action="store_const",
        const="text",
        default=argparse.SUPPRESS,
        help="Compact plain-text output (smallest for agents)",
    )
    _io.add_common_client_flags(grp, suppress_defaults=suppress_defaults)


def _add_exec_flags(p: argparse.ArgumentParser, *, operation: po_catalog.Operation) -> None:
    provs = ", ".join(po_catalog.valid_provider_ids(operation))
    rg = p.add_argument_group("Routing, cache & provider options")
    rg.add_argument(
        "--routing-mode", choices=_ROUTING, default="auto", help="Provider routing mode"
    )
    rg.add_argument(
        "--provider", action="append", default=None, metavar="ID", help=f"Repeatable: {provs}"
    )
    rg.add_argument(
        "--no-fallback", action="store_true", help="Disable fallback on provider failure"
    )
    rg.add_argument(
        "--binding-id", default=None, metavar="UUID", help="Pin project credential binding"
    )
    rg.add_argument("--cache-mode", choices=("auto", "live", "cached"), default="auto")
    rg.add_argument(
        "--provider-options",
        default=None,
        metavar="JSON",
        help=f"JSON object, @file, or @- (see 'polyweb options {operation} [provider]')",
    )
    rg.add_argument("--project", default=None, metavar="UUID", help="Project UUID override")
    rg.add_argument(
        "--deadline-ms",
        type=_io.positive_int,
        default=None,
        metavar="MS",
        help="Relative request deadline (ms from now)",
    )
    og = p.add_argument_group("Output & client")
    og.add_argument(
        "--text",
        dest="output",
        action="store_const",
        const="text",
        default=argparse.SUPPRESS,
        help="Compact plain-text output (smallest for agents)",
    )
    og.add_argument(
        "--slim",
        action="store_true",
        help="Omit waterfall/usage/provider_metadata in JSON output",
    )
    _io.add_common_client_flags(og, suppress_defaults=True)


def _build_parser() -> _ClientParser:
    epilog = (
        "Run 'polyweb <cmd> --help' for flags and 'polyweb options <search|fetch> [provider]'\n"
        "before using --provider-options.\n\n"
        "Examples:\n"
        '  polyweb search "python asyncio" --limit 5 --text\n'
        "  polyweb options search tavily\n"
        '  polyweb search "ai news" --routing-mode require --provider tavily '
        '--provider-options \'{"tavily":{"time_range":"week"}}\' --slim --compact'
    )
    parser = _ClientParser(
        prog="polyweb",
        usage="polyweb [options] <command> [args]",
        description="Polyweb search and fetch CLI.",
        epilog=epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _add_output_and_client_flags(parser)
    sub = parser.add_subparsers(dest="command", required=True, prog="polyweb")

    ps = sub.add_parser(
        "search",
        usage="polyweb search [options] <query>",
        help="Search the web via Polyweb",
        epilog=(
            "Examples:\n"
            '  polyweb search "weather" --limit 5 --text\n'
            '  polyweb search "ml" --routing-mode require --provider serper '
            '--provider-options \'{"serper":{"search_type":"scholar"}}\' --slim --compact'
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sg = ps.add_argument_group("Search options")
    sg.add_argument("query", help="Search query text")
    sg.add_argument("--limit", type=int, default=None, metavar="N", help="Max results (1..100)")
    sg.add_argument("--mode", choices=("turbo", "fast", "basic", "advanced"), default=None)
    sg.add_argument(
        "--domain", action="append", default=None, metavar="HOST", help="Repeatable domain filter"
    )
    sg.add_argument("--language", default=None, metavar="CODE", help="Language code (e.g. en)")
    sg.add_argument(
        "--country",
        dest="country_code",
        default=None,
        metavar="CC",
        help="2-letter ISO code (e.g. US)",
    )
    sg.add_argument(
        "--max-chars-per-result",
        type=int,
        default=None,
        metavar="N",
        help="Max text chars per result",
    )
    sg.add_argument(
        "--max-chars-total", type=int, default=None, metavar="N", help="Max total text chars"
    )
    sg.add_argument("--extra-bundles", type=int, default=None, metavar="N")
    sg.add_argument("--fanout", action="store_true", help="Query multiple providers and merge")
    _add_exec_flags(ps, operation="search")

    pf = sub.add_parser(
        "fetch",
        usage="polyweb fetch [options] <url>",
        help="Fetch a web document via Polyweb",
        epilog=(
            "Examples:\n"
            "  polyweb fetch https://example.com --max-chars 4000 --text\n"
            "  polyweb fetch https://example.com --routing-mode require --provider firecrawl "
            '--provider-options \'{"firecrawl":{"only_main_content":true}}\' --raw'
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    fg = pf.add_argument_group("Fetch options")
    fg.add_argument("url", help="HTTP/HTTPS URL to fetch")
    fg.add_argument(
        "--max-chars", type=int, default=None, metavar="N", help="Max content characters"
    )
    fg.add_argument("--pdf-pages", type=int, default=None, metavar="N", help="PDF pages to extract")
    fg.add_argument("--json-extract", action="store_true", help="Enable structured JSON extraction")
    fg.add_argument("--enhanced", action="store_true", help="Use enhanced browser/proxy fetch")
    fg.add_argument(
        "--zero-data-retention", action="store_true", help="Disable caching/payload logs"
    )
    fg.add_argument("--raw", action="store_true", help="Write raw document content only to stdout")
    _add_exec_flags(pf, operation="fetch")

    po = sub.add_parser(
        "options",
        usage="polyweb options <search|fetch> [provider] [--query TEXT] [output-options]",
        help="Inspect valid providerOptions schemas offline",
        epilog=(
            "Examples:\n"
            "  polyweb options search\n"
            "  polyweb options search tavily\n"
            "  polyweb options fetch firecrawl --query actions"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    po.add_argument("operation", choices=("search", "fetch"), help="Operation to inspect")
    po.add_argument("provider", nargs="?", default=None, help="Optional provider ID")
    po.add_argument(
        "-q", "--query", nargs="+", default=None, metavar="TEXT", help="Filter options or routes"
    )
    po.add_argument("--schema", action="store_true", help="Emit compacted JSON schema")
    po_out = po.add_argument_group("Output")
    po_out.add_argument(
        "--text",
        dest="output",
        action="store_const",
        const="text",
        default=argparse.SUPPRESS,
        help="Compact signature text (default)",
    )
    po_out.add_argument("--output", choices=("text", "json", "compact"), default=argparse.SUPPRESS)
    po_out.add_argument(
        "--json", dest="output", action="store_const", const="json", default=argparse.SUPPRESS
    )
    po_out.add_argument(
        "--compact", dest="output", action="store_const", const="compact", default=argparse.SUPPRESS
    )

    pr = sub.add_parser(
        "result",
        usage="polyweb result [options] <request_id>",
        help="Retrieve a stored search/fetch result by request_id",
    )
    pr.add_argument("request_id", help="Request/trace ID from a prior search or fetch")
    pr.add_argument("--view", choices=("summary", "full"), default="summary")
    pr.add_argument(
        "--deadline-ms",
        type=_io.positive_int,
        default=None,
        help="Relative request deadline (ms from now)",
    )
    _add_output_and_client_flags(pr, suppress_defaults=True)

    ph = sub.add_parser(
        "health",
        usage="polyweb health [options]",
        help="Check Polyweb API health",
    )
    ph.add_argument("--ready", action="store_true", help="Check readiness probe")
    _add_output_and_client_flags(ph, suppress_defaults=True)

    pc = sub.add_parser(
        "config",
        usage="polyweb config <set|set-api-key|clear-api-key|show|profiles|use> [options]",
        help="Manage client profiles and API keys",
    )
    _add_output_and_client_flags(pc, suppress_defaults=True)
    csub = pc.add_subparsers(dest="config_command", required=True, prog="polyweb config")
    for name in ("set", "set-api-key", "clear-api-key", "show", "profiles", "use"):
        cp = csub.add_parser(name)
        _add_output_and_client_flags(cp, suppress_defaults=True)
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


def _slim_search(resp: mc.SearchResponse) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    for r in resp.results:
        row: dict[str, Any] = {"title": r.title, "url": str(r.url), "snippet": r.snippet}
        if r.published_at is not None:
            row["published_at"] = r.published_at.isoformat()
        if r.source is not None:
            row["source"] = r.source
        if r.score is not None:
            row["score"] = r.score
        items.append(row)
    out: dict[str, Any] = {"query": resp.query, "provider": resp.provider, "results": items}
    if resp.total_results is not None:
        out["total_results"] = resp.total_results
    if resp.truncated:
        out["truncated"] = True
    if resp.cache is not None:
        out["cache"] = {"cached": resp.cache.cached, "tier": resp.cache.tier.value}
    if resp.usage is not None and resp.usage.request_id is not None:
        out["request_id"] = resp.usage.request_id
    return out


def _slim_fetch(resp: mc.FetchResponse) -> dict[str, Any]:
    d = resp.document
    doc: dict[str, Any] = {
        "url": str(d.url),
        "content": d.content,
        "fetched_at": d.fetched_at.isoformat(),
    }
    if d.title is not None:
        doc["title"] = d.title
    if d.content_type is not None:
        doc["content_type"] = d.content_type
    if d.metadata:
        doc["metadata"] = d.metadata
    out: dict[str, Any] = {"provider": resp.provider, "document": doc}
    if resp.cache is not None:
        out["cache"] = {"cached": resp.cache.cached, "tier": resp.cache.tier.value}
    if resp.usage is not None and resp.usage.request_id is not None:
        out["request_id"] = resp.usage.request_id
    return out


def _print_search(resp: mc.SearchResponse) -> None:
    tot = f" total={resp.total_results}" if resp.total_results is not None else ""
    c = f" cache={resp.cache.tier.value}" if resp.cache is not None else ""
    tr = " truncated=true" if resp.truncated else ""
    rid = f" request_id={resp.usage.request_id}" if resp.usage and resp.usage.request_id else ""
    print(f"provider={resp.provider} results={len(resp.results)}{tot}{c}{tr}{rid}")
    for i, item in enumerate(resp.results, 1):
        snip = f"\n    {' '.join(item.snippet.split())}" if item.snippet.strip() else ""
        print(f"[{i}] {' '.join(item.title.split())}\n    {item.url}{snip}")


def _print_fetch(resp: mc.FetchResponse) -> None:
    d, c = resp.document, resp.cache.tier.value if resp.cache else None
    rid = resp.usage.request_id if resp.usage else None
    rows = (("title", d.title), ("url", d.url), ("provider", resp.provider))
    extra = (("content_type", d.content_type), ("cache", c), ("request_id", rid))
    print("\n".join(f"{k}: {v}" for k, v in (*rows, *extra) if v) + f"\n\n{d.content}")


def _print_replay(resp: rr_m.ResultReplayResponse) -> None:
    s = resp.summary
    head = f"request_id={resp.request_id} operation={resp.operation} provider={s.provider}"
    if isinstance(s, rr_m.SearchResultSummary):
        head += f" results={s.result_count}"
    else:
        head += f" content_chars={s.content_chars}"
    print(head)
    if isinstance(resp.result, mc.SearchResponse):
        _print_search(resp.result)
    elif isinstance(resp.result, mc.FetchResponse):
        _print_fetch(resp.result)


def _cmd_options(ns: _Ns) -> int:
    if ns.schema and ns.output == "text":
        raise _io.CliUsageError(
            "--schema cannot be combined with --text; use --schema with --compact or --json"
        )
    op = cast(po_catalog.Operation, ns.operation)
    query = " ".join(ns.query) if isinstance(ns.query, list) else ns.query
    payload = po_catalog.describe_provider_options(
        op, provider=ns.provider, query=query, surface="cli"
    )
    if ns.output in {"json", "compact"} or ns.schema:
        compact = ns.output != "json"
        _io.emit_json(payload, compact=compact)
        return _io.ExitCode.OK
    print(po_hints.render_provider_options_text(payload))
    return _io.ExitCode.OK


def _resolve_target(ns: _Ns, store: _Store) -> creds.ResolvedClientTarget:
    return store.resolve_target(
        profile_name=_checked_profile(ns),
        api_url=ns.api_url,
        allow_insecure_http=ns.allow_insecure_http,
        project_id=getattr(ns, "project", None),
    )


async def _cmd_api(ns: _Ns, store: _Store, fmt: _Fmt, transport: _Tx) -> int:
    t = _resolve_target(ns, store)
    req_s: mc.SearchRequest | None = None
    req_f: mc.FetchRequest | None = None
    if ns.command == "search":
        doms = tuple(ns.domain or ())
        req_s = _build_req(ns, t.project_id, mc.SearchRequest, _S_FIELDS, domains=doms)
    elif ns.command == "fetch":
        req_f = _build_req(ns, t.project_id, mc.FetchRequest, _F_FIELDS)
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
        if req_s is not None:
            resp = await api.search(req_s, deadline_ms=deadline_ms)
            data: Any = _slim_search(resp) if ns.slim else resp
            return _emit(fmt, data, lambda: _print_search(resp))
        if req_f is not None:
            fresp = await api.fetch(req_f, deadline_ms=deadline_ms)
            if ns.raw:
                sys.stdout.write(fresp.document.content)
                return _io.ExitCode.OK
            fdata: Any = _slim_fetch(fresp) if ns.slim else fresp
            return _emit(fmt, fdata, lambda: _print_fetch(fresp))
        if ns.command == "result":
            rresp = await api.get_result(
                ns.request_id, view=cast(rr_m.ReplayView, ns.view), deadline_ms=deadline_ms
            )
            return _emit(fmt, rresp, lambda: _print_replay(rresp))
        hdata = await (api.ready() if ns.ready else api.health())
        return _emit(fmt, hdata, lambda: print("\n".join(f"{k}: {v}" for k, v in hdata.items())))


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


def _sniff_client_output_format(argv: Sequence[str]) -> _Fmt:
    pre = argv[: argv.index("--")] if "--" in argv else argv
    found: str | None = None
    for i, tok in enumerate(pre):
        if tok in {"--json", "--compact", "--text"}:
            found = tok[2:]
        elif tok == "--output" and i + 1 < len(pre) and pre[i + 1] in {"json", "compact", "text"}:
            found = pre[i + 1]
        elif tok.startswith("--output=") and tok[9:] in {"json", "compact", "text"}:
            found = tok[9:]
    return _io.resolve_output_format(found)


async def _run(
    argv: Sequence[str] | None = None, *, store: _Store | None = None, transport: _Tx = None
) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    fmt = _sniff_client_output_format(raw)
    cmd_op: po_catalog.Operation | None = None
    try:
        _io.reject_secret_flags(raw)
        ns = _parse_with_command_hint(_build_parser(), raw)
        fmt = _io.resolve_output_format(ns.output)
        if ns.command in ("search", "fetch"):
            cmd_op = cast(po_catalog.Operation, ns.command)
        if ns.command == "options":
            return _cmd_options(ns)
        s = store if store is not None else creds.FileCredentialStore()
        if ns.command == "config":
            return _cmd_config(ns, s, fmt)
        return await _cmd_api(ns, s, fmt, transport)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else (0 if exc.code is None else 1)
    except (_io.CliUsageError, PolywebClientError) as exc:
        return _io.emit_error(exc, output_format=fmt)
    except ValidationError as exc:
        if cmd_op is not None:
            msg = po_hints.format_request_validation_error(exc, operation=cmd_op, surface="cli")
        else:
            parts = [
                f"{'.'.join(map(str, e['loc']))}: {e['msg']}".lstrip(": ") for e in exc.errors()
            ]
            msg = "; ".join(parts) or "invalid request"
        return _io.emit_error(_io.CliUsageError(msg), output_format=fmt)
    except (creds.CredentialStoreError, ValueError, OSError) as exc:
        return _io.emit_error(_io.CliUsageError(str(exc)), output_format=fmt)


def main(argv: Sequence[str] | None = None) -> None:
    raise SystemExit(asyncio.run(_run(argv)))


__all__ = ["_run", "main"]
