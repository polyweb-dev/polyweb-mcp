"""Progressive discovery gateway (discover + safety-split execution) for Admin MCP."""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass
from typing import Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.tools.base import Tool
from pydantic import StrictBool

from polyweb.mcp import admin_auth as auth
from polyweb.mcp import admin_policy as pol

type _Bucket = Literal["admin_read", "admin_write", "admin_destructive"]
_MAX_SCHEMAS, _MAX_EXACT = 12, 10
_SAFE_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_SECRET_PREFIXES = ("fs_live_", "sk_", "pk_", "ghp_", "tvly_")


@dataclass(frozen=True, slots=True)
class _Entry:
    name: str
    domain: pol.AdminToolset
    safety: tuple[pol.ToolSafety, ...]
    bucket: _Bucket
    tool: Tool
    schema: dict[str, Any]
    summary: str
    required: tuple[str, ...]
    blob: str


def _bucket_for(safety: tuple[pol.ToolSafety, ...]) -> _Bucket:
    if pol.ToolSafety.DESTRUCTIVE in safety:
        return "admin_destructive"
    return "admin_read" if all(s is pol.ToolSafety.READ for s in safety) else "admin_write"


def _strip_confirm(schema: dict[str, Any]) -> dict[str, Any]:
    out = dict(schema)
    if isinstance(props := out.get("properties"), dict) and "confirm" in props:
        out["properties"] = {k: v for k, v in props.items() if k != "confirm"}
    if isinstance(req := out.get("required"), list) and "confirm" in req:
        rem = [k for k in req if k != "confirm"]
        out["required"] = rem if rem else out.pop("required", None)
        if not rem:
            out.pop("required", None)
    return out


def _build_catalog(staging: FastMCP) -> dict[str, _Entry]:
    meta, catalog = pol.server_tool_meta(staging), dict[str, _Entry]()
    for tool in staging._tool_manager.list_tools():
        if (tool_meta := meta.get(tool.name)) is None:
            raise RuntimeError(f"admin tool {tool.name!r} is missing safety policy metadata")
        ts, sf = tool_meta
        bkt = _bucket_for(sf)
        sc = _strip_confirm(tool.parameters) if bkt == "admin_destructive" else tool.parameters
        summary = ((tool.description or "").splitlines() or [tool.name])[0].strip()
        req = tuple(sc.get("required", ())) if isinstance(sc.get("required"), list) else ()
        p_keys = (
            " ".join(sc.get("properties", ())) if isinstance(sc.get("properties"), dict) else ""
        )
        blob = f"{tool.name} {ts.value} {summary} {p_keys}".casefold()
        catalog[tool.name] = _Entry(tool.name, ts, sf, bkt, tool, sc, summary, req, blob)
    return catalog


def _fmt(e: _Entry, *, with_schema: bool) -> dict[str, Any]:
    item: dict[str, Any] = {
        "action": e.name,
        "domain": e.domain.value,
        "tool": e.bucket,
        "summary": e.summary,
    }
    if pol.ToolSafety.SECRET_WRITE in e.safety:
        item["secret_write"] = True
    if e.required:
        item["required"] = list(e.required)
    if with_schema:
        item["params"] = e.schema
    return item


def _match_query(entries: list[_Entry], query: str) -> list[_Entry]:
    toks = [tok for tok in query.casefold().split() if tok]
    if not toks:
        return entries
    if exact := [e for e in entries if all(t in e.blob for t in toks)]:
        return exact
    scored = [(sum(t in e.blob for t in toks), e) for e in entries]
    return [e for sc, e in sorted(scored, key=lambda x: (-x[0], x[1].name)) if sc > 0]


def _safe_id(raw: str) -> bool:
    return (
        bool(_SAFE_ID_RE.fullmatch(raw))
        and not raw.startswith(_SECRET_PREFIXES)
        and pol.redact_secrets(raw) == raw
    )


def _lookup(catalog: dict[str, _Entry], bucket: _Bucket, action: str) -> _Entry:
    if (entry := catalog.get(action)) is None:
        sug = (
            difflib.get_close_matches(action, list(catalog), n=3, cutoff=0.5)
            if _safe_id(action)
            else []
        )
        ref = f"'{action}'" if _safe_id(action) else "(invalid)"
        hint = f"; closest allowed: {', '.join(sug)}" if sug else ""
        raise pol.AdminMcpError.policy_denied(
            f"action {ref} is unknown or not permitted by policy{hint}"
        )
    if entry.bucket != bucket:
        raise pol.AdminMcpError.validation(
            f"action '{entry.name}' must be called via {entry.bucket}, not {bucket}"
        )
    return entry


async def _invoke(
    e: _Entry, ctx: auth.McpContext, params: dict[str, Any] | None, *, confirm: bool | None
) -> dict[str, Any]:
    if params is not None and not isinstance(params, dict):
        raise pol.AdminMcpError.validation("invalid input parameters")
    args: dict[str, Any] = dict(params or {})
    if e.bucket == "admin_destructive":
        pol.require_confirm(confirm is True, e.name)
        if "confirm" in args and args["confirm"] is not True:
            raise pol.AdminMcpError.validation("invalid input parameters")
        if "confirm" in e.tool.fn_metadata.arg_model.model_fields:
            args["confirm"] = True
    direct = {e.tool.context_kwarg: ctx} if e.tool.context_kwarg else None
    res = await e.tool.fn_metadata.call_fn_with_arg_validation(
        e.tool.fn, e.tool.is_async, args, direct
    )
    return res if isinstance(res, dict) else {"result": res}


def _by_names(catalog: dict[str, _Entry], names: list[str]) -> dict[str, Any]:
    if not (1 <= len(names) <= _MAX_EXACT):
        raise pol.AdminMcpError.validation(f"actions must contain 1 to {_MAX_EXACT} names")
    unique = list(dict.fromkeys(names))
    found = [_fmt(catalog[n], with_schema=True) for n in unique if n in catalog]
    missing = [n if _safe_id(n) else "?" for n in unique if n not in catalog]
    out: dict[str, Any] = {"count": len(found), "actions": found}
    return out | ({"not_found": missing} if missing else {})


def _register_discover(
    server: FastMCP, catalog: dict[str, _Entry], domains: list[str], safeties: list[str]
) -> None:
    desc = (
        "Discover allowed Polyweb admin actions and compact parameter schemas. "
        "Pass include_schema=true or actions=[...] to fetch schemas in one call."
    )
    ann = pol.tool_annotations("Discover Admin Actions", pol.ToolSafety.READ)

    @server.tool(name="admin_discover", description=desc, annotations=ann)
    async def admin_discover(
        domain: str | None = None,
        query: str | None = None,
        actions: list[str] | None = None,
        safety: str | None = None,
        include_schema: bool = False,
    ) -> dict[str, Any]:
        if actions is not None:
            return _by_names(catalog, actions)
        if domain is not None and domain not in domains:
            raise pol.AdminMcpError.validation(f"disallowed domain; allowed: {', '.join(domains)}")
        if safety is not None and safety not in safeties:
            raise pol.AdminMcpError.validation(f"disallowed safety; allowed: {', '.join(safeties)}")
        items = list(catalog.values())
        if domain is not None:
            items = [e for e in items if e.domain.value == domain]
        if safety is not None:
            items = [e for e in items if any(s.value == safety for s in e.safety)]
        if query:
            items = _match_query(items, query)
        trunc = include_schema and len(items) > _MAX_SCHEMAS
        shown = items[:_MAX_SCHEMAS] if trunc else items
        out: dict[str, Any] = {
            "count": len(items),
            "actions": [_fmt(e, with_schema=include_schema) for e in shown],
        }
        if domain is None and not query:
            out["domains"] = domains
        if trunc:
            out |= {"truncated": True, "hint": "Filter by domain, query, or actions=[...]."}
        return out


def _bucket_open_world(catalog: dict[str, _Entry], bucket: _Bucket) -> bool:
    return any(
        bool(e.tool.annotations and e.tool.annotations.openWorldHint)
        for e in catalog.values()
        if e.bucket == bucket
    )


def _register_executors(server: FastMCP, catalog: dict[str, _Entry]) -> None:
    buckets = {e.bucket for e in catalog.values()}
    if "admin_read" in buckets:
        ann = pol.tool_annotations(
            "Execute Read Admin Action",
            pol.ToolSafety.READ,
            open_world=_bucket_open_world(catalog, "admin_read"),
        )

        @server.tool(
            name="admin_read",
            description="Execute an allowed read-only admin action from admin_discover.",
            annotations=ann,
        )
        async def admin_read(
            ctx: auth.McpContext, action: str, params: dict[str, Any] | None = None
        ) -> dict[str, Any]:
            return await _invoke(_lookup(catalog, "admin_read", action), ctx, params, confirm=None)

    if "admin_write" in buckets:
        ann = pol.tool_annotations(
            "Execute Write Admin Action",
            pol.ToolSafety.WRITE,
            open_world=_bucket_open_world(catalog, "admin_write"),
        )

        @server.tool(
            name="admin_write",
            description="Execute an allowed non-destructive write action from admin_discover.",
            annotations=ann,
        )
        async def admin_write(
            ctx: auth.McpContext, action: str, params: dict[str, Any] | None = None
        ) -> dict[str, Any]:
            return await _invoke(_lookup(catalog, "admin_write", action), ctx, params, confirm=None)

    if "admin_destructive" in buckets:
        ann = pol.tool_annotations(
            "Execute Destructive Admin Action",
            pol.ToolSafety.DESTRUCTIVE,
            open_world=_bucket_open_world(catalog, "admin_destructive"),
        )

        @server.tool(
            name="admin_destructive",
            description="Execute an allowed destructive admin action (requires confirm=true).",
            annotations=ann,
        )
        async def admin_destructive(
            ctx: auth.McpContext,
            action: str,
            params: dict[str, Any] | None = None,
            confirm: StrictBool = False,
        ) -> dict[str, Any]:
            e = _lookup(catalog, "admin_destructive", action)
            return await _invoke(e, ctx, params, confirm=confirm)


def build_progressive_server(
    staging: FastMCP, *, host: str, stateless_http: bool, version: str
) -> FastMCP:
    """Wrap a normalized staging server in the progressive discovery gateway."""
    catalog = _build_catalog(staging)
    doms = [ts.value for ts in pol.AdminToolset if any(e.domain is ts for e in catalog.values())]
    sfs = [sf.value for sf in pol.ToolSafety if any(sf in e.safety for e in catalog.values())]
    bks = {e.bucket for e in catalog.values()}
    execs = [b for b in ("admin_read", "admin_write", "admin_destructive") if b in bks]
    inst = (
        "Polyweb Admin MCP (progressive discovery). Call admin_discover with domain/query "
        f"and include_schema=true first, then execute via: {', '.join(execs) or 'none'}."
    )
    srv = FastMCP("polyweb-admin", host=host, stateless_http=stateless_http, instructions=inst)
    srv._mcp_server.version = version
    _register_discover(srv, catalog, doms, sfs)
    _register_executors(srv, catalog)
    pol.normalize_server_tools(srv)
    disc = next(t for t in srv._tool_manager.list_tools() if t.name == "admin_discover")
    if isinstance(props := disc.parameters.get("properties"), dict):
        if doms and isinstance(props.get("domain"), dict):
            props["domain"]["enum"] = [*doms, None]
        if len(sfs) > 1 and isinstance(props.get("safety"), dict):
            props["safety"]["enum"] = [*sfs, None]
        elif len(sfs) <= 1:
            props.pop("safety", None)
    return srv
