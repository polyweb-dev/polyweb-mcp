"""Compact CLI text rendering and secret-safe validation error hints for ``providerOptions``."""

from __future__ import annotations

import difflib
import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from pydantic import ValidationError

from polyweb.services import provider_options_catalog as cat
from polyweb.services.api_client import redact_secrets

_CAMEL_RE = re.compile(r"([a-z0-9])([A-Z])")
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_ABBREV_MAP: Mapping[str, str] = {
    "max": "maximum",
    "min": "minimum",
    "num": "number",
    "len": "length",
    "lang": "language",
    "tok": "tokens",
    "token": "tokens",
    "chars": "characters",
    "char": "characters",
    "docs": "documents",
    "doc": "document",
    "req": "request",
    "resp": "response",
    "pub": "published",
    "fmt": "format",
    "fmts": "formats",
}
_TRUNCATION_NOTE = (
    "note: some enums or nested objects are abbreviated; pass --schema for full types."
)


class _RenderTracker:
    """Tracks whether signature text truncated any enum or nested object."""

    __slots__ = ("truncated",)

    def __init__(self) -> None:
        self.truncated = False


def _format_bounds(schema: Mapping[str, Any], keys: tuple[str, str], *, prefix: str = "") -> str:
    lo, hi = schema.get(keys[0]), schema.get(keys[1])
    if lo is not None and hi is not None:
        return f" ({prefix}{lo}..{hi})"
    if lo is not None:
        return f" ({prefix}>={lo})"
    if hi is not None:
        return f" ({prefix}<={hi})"
    return ""


def _format_object_expr(schema: Mapping[str, Any], *, depth: int, tracker: _RenderTracker) -> str:
    props = schema.get("properties")
    if isinstance(props, dict) and props:
        if depth >= 1:
            tracker.truncated = True
            keys = list(props)
            shown = ", ".join(keys[:6]) + (f", +{len(keys) - 6}" if len(keys) > 6 else "")
            return f"object{{{shown}}}"
        parts = [
            f"{k}: {_format_type_expr(v, depth=depth + 1, tracker=tracker)}"
            for k, v in props.items()
        ]
        return "{" + ", ".join(parts) + "}"
    add = schema.get("additionalProperties")
    if isinstance(add, dict) and "type" in add:
        return f"dict[str, {_format_type_expr(add, depth=depth + 1, tracker=tracker)}]"
    return "object"


def _format_scalar_expr(schema: Mapping[str, Any], kind: object) -> str:
    base = {"integer": "int", "number": "float", "string": "str", "boolean": "bool"}.get(
        str(kind), str(kind or "any")
    )
    parts = [base]
    for bounds in (
        _format_bounds(schema, ("minimum", "maximum")),
        _format_bounds(schema, ("minLength", "maxLength"), prefix="len "),
    ):
        if bounds:
            parts.append(bounds.strip())
    if "pattern" in schema:
        parts.append(f"/{schema['pattern']}/")
    if "default" in schema:
        parts.append(f"default={schema['default']!r}")
    return " ".join(parts)


def _primary_type(raw_type: object) -> str | None:
    if isinstance(raw_type, str):
        return raw_type
    if isinstance(raw_type, list):
        non_null: list[str] = [str(t) for t in raw_type if isinstance(t, str) and t != "null"]
        return non_null[0] if len(non_null) == 1 else (" | ".join(non_null) if non_null else "null")
    return None


def _format_type_expr(
    schema: Mapping[str, Any], *, depth: int = 0, tracker: _RenderTracker | None = None
) -> str:
    tr = tracker if tracker is not None else _RenderTracker()
    if "enum" in schema:
        vals = [v for v in schema["enum"] if v is not None]
        if len(vals) > 8:
            tr.truncated = True
        rendered = [repr(v).replace("'", '"') for v in vals[: 8 if len(vals) <= 8 else 6]]
        return "|".join(rendered) + (f"|...({len(vals)})" if len(vals) > 8 else "")
    if "const" in schema:
        return repr(schema["const"]).replace("'", '"')
    if "anyOf" in schema and isinstance(schema["anyOf"], list):
        branches = [b for b in schema["anyOf"] if b != {"type": "null"}]
        return " | ".join(_format_type_expr(b, depth=depth, tracker=tr) for b in branches)
    kind = _primary_type(schema.get("type"))
    if kind == "array":
        items = schema.get("items")
        inner = (
            _format_type_expr(items, depth=depth, tracker=tr) if isinstance(items, dict) else "any"
        )
        bounds = _format_bounds(schema, ("minItems", "maxItems"), prefix="items ")
        return f"list[{inner}]{bounds}"
    if kind == "object":
        return _format_object_expr(schema, depth=depth, tracker=tr)
    return _format_scalar_expr(schema, kind)


def _render_route_lines(routes: Sequence[Mapping[str, Any]], *, indent: str) -> list[str]:
    out: list[str] = []
    for r in routes:
        res = f".{r['resource']}" if r.get("resource") else ""
        opts = f" options=[{', '.join(r['options'])}]" if r.get("options") else ""
        out.append(f"{indent}- {r['platform']}{res}: {r['summary']}{opts}")
        if isinstance(r.get("example"), Mapping):
            ex_json = json.dumps(dict(r["example"]), separators=(",", ":"))
            out.append(f"{indent}  example: {ex_json}")
    return out


def _render_overview_text(op: str, payload: Mapping[str, Any]) -> str:
    lines = [f"{op} providerOptions providers:"]
    for prov, info in payload["providers"].items():
        if "route_count" in info:
            plats = ", ".join(info.get("platforms", []))
            lines.append(f"  {prov}: {info['summary']} [{plats}]")
        else:
            lines.append(f"  {prov}: {info['summary']}")
            lines.append(f"    keys: {', '.join(info['options'])}")
    if payload.get("hint"):
        lines.append(payload["hint"])
    return "\n".join(lines)


def _render_matches_text(op: str, payload: Mapping[str, Any], tracker: _RenderTracker) -> str:
    q = payload.get("query", "")
    matches = payload["matches"]
    if not matches:
        provs = ", ".join(payload["providers"])
        return f"No {op} providerOptions matched {q!r}. Providers: {provs}"
    lines = [f"{op} providerOptions matching {q!r}:"]
    for prov, info in matches.items():
        if "routes" in info:
            lines.append(f"  {prov} ({info['total_matches']} routes):")
            lines.extend(_render_route_lines(info["routes"], indent="    "))
        else:
            lines.append(f"  {prov}:")
            for fname, fschema in info["properties"].items():
                lines.append(f"    {fname}: {_format_type_expr(fschema, tracker=tracker)}")
    if tracker.truncated:
        lines.append(_TRUNCATION_NOTE)
    return "\n".join(lines)


def _render_routes_text(
    op: str, prov: str, payload: Mapping[str, Any], tracker: _RenderTracker
) -> str:
    if "platforms" in payload:
        lines = [f"{op} providerOptions.{prov} ({payload['route_count']} routes):"]
        for plat, resources in payload["platforms"].items():
            rs = f": {', '.join(resources)}" if resources else ""
            lines.append(f"  {plat}{rs}")
        lines.append(payload["hint"])
        return "\n".join(lines)
    lines = [
        f"{op} providerOptions.{prov} routes matching {payload['query']!r} "
        f"({len(payload['routes'])}/{payload['total_matches']}):"
    ]
    lines.extend(_render_route_lines(payload["routes"], indent="  "))
    opt_props = payload.get("options_schema", {}).get("properties", {})
    if opt_props:
        lines.append("option types:")
        for fname, fschema in opt_props.items():
            lines.append(f"  {fname}: {_format_type_expr(fschema, tracker=tracker)}")
    if tracker.truncated:
        lines.append(_TRUNCATION_NOTE)
    lines.append(payload["usage"])
    return "\n".join(lines)


def render_provider_options_text(payload: Mapping[str, Any]) -> str:
    """Render a :func:`describe_provider_options` payload in ultra-compact CLI text form."""

    op = payload["operation"]
    tracker = _RenderTracker()
    if "providers" in payload and "matches" not in payload:
        return _render_overview_text(op, payload)
    if "matches" in payload:
        return _render_matches_text(op, payload, tracker)
    prov = payload["provider"]
    if "platforms" in payload or "routes" in payload:
        return _render_routes_text(op, prov, payload, tracker)
    header = f"{op} providerOptions.{prov}"
    if payload.get("query"):
        header += f" (filter={payload['query']!r})"
    lines = [f"{header}:"]
    props = payload.get("schema", {}).get("properties", {})
    req = set(payload.get("schema", {}).get("required", ()))
    if not props:
        all_keys = ", ".join(payload.get("all_options", ()))
        lines.append(f"  (no options matched; all keys: {all_keys})")
    for fname, fschema in props.items():
        star = "*" if fname in req else ""
        lines.append(f"  {fname}{star}: {_format_type_expr(fschema, tracker=tracker)}")
    if tracker.truncated:
        lines.append(_TRUNCATION_NOTE)
    lines.extend(f"note: {note}" for note in payload.get("notes", ()))
    if payload.get("usage"):
        lines.append(payload["usage"])
    return "\n".join(lines)


def _to_snake(name: str) -> str:
    return _CAMEL_RE.sub(r"\1_\2", name).replace("-", "_").lower()


def _norm_tokens(name: str) -> set[str]:
    return {_ABBREV_MAP.get(t, t) for t in _TOKEN_RE.findall(_to_snake(name))}


def _schema_node_keys(node: Any) -> tuple[str, ...]:
    if not isinstance(node, dict):
        return ()
    if isinstance(node.get("properties"), dict):
        return tuple(str(k) for k in node["properties"])
    if isinstance(node.get("anyOf"), list):
        keys: list[str] = []
        for branch in node["anyOf"]:
            if isinstance(branch, dict) and isinstance(branch.get("properties"), dict):
                keys.extend(str(k) for k in branch["properties"])
        return tuple(dict.fromkeys(keys))
    return ()


def _walk_schema_path(node: Any, segments: Sequence[str]) -> Any:
    for segment in segments:
        if isinstance(node, dict) and isinstance(node.get("properties"), dict):
            node = node["properties"].get(segment)
        elif isinstance(node, dict) and _primary_type(node.get("type")) == "array":
            node = node.get("items")
        else:
            return None
    return node


def _valid_keys_for_path(operation: cat.Operation, loc: Sequence[str | int]) -> tuple[str, ...]:
    parts = [str(p) for p in loc]
    if parts and parts[0] == "request":
        parts = parts[1:]
    if not parts:
        return ()
    if len(parts) == 1:
        req_model = cat.request_model_for(operation)
        return tuple(str(f.alias or name) for name, f in req_model.model_fields.items())
    if parts[0] in ("providerOptions", "provider_options"):
        if len(parts) == 2:
            return cat.valid_provider_ids(operation)
        prov = parts[1]
        if prov not in cat.provider_option_models(operation):
            return ()
        target = _walk_schema_path(cat.compacted_provider_schema(operation, prov), parts[2:-1])
        return _schema_node_keys(target)
    if parts[0] == "routing" and len(parts) == 2:
        return ("mode", "providers", "allow_fallback", "binding_id")
    return ()


def _suggest_key(bad_key: str, valid_keys: Sequence[str]) -> str | None:
    if not valid_keys:
        return None
    snake = _to_snake(bad_key)
    for candidate in valid_keys:
        if candidate.lower() == snake or _to_snake(candidate) == snake:
            return candidate
    if close := difflib.get_close_matches(snake, list(valid_keys), n=1, cutoff=0.6):
        return close[0]
    bad_toks = _norm_tokens(bad_key)
    if len(bad_toks) < 2:
        return None
    scored: list[tuple[float, float, int, str]] = []
    for cand in valid_keys:
        cand_toks = _norm_tokens(cand)
        overlap = len(bad_toks & cand_toks)
        coverage = overlap / len(bad_toks)
        if overlap >= 2 and coverage >= 0.67:
            jaccard = overlap / len(bad_toks | cand_toks)
            scored.append((coverage, jaccard, -len(cand), cand))
    if scored:
        scored.sort(reverse=True)
        return scored[0][3]
    return None


def _find_nested_key_path(
    operation: cat.Operation, loc: Sequence[str | int], bad_key: str
) -> str | None:
    """Return ``child.key`` if ``bad_key`` belongs inside a child object of the current schema."""

    parts = [str(p) for p in loc]
    if parts and parts[0] == "request":
        parts = parts[1:]
    if len(parts) < 3 or parts[0] not in ("providerOptions", "provider_options"):
        return None
    prov = parts[1]
    if prov not in cat.provider_option_models(operation):
        return None
    parent = _walk_schema_path(cat.compacted_provider_schema(operation, prov), parts[2:-1])
    if not isinstance(parent, dict) or not isinstance(parent.get("properties"), dict):
        return None
    target_snake = _to_snake(bad_key)
    for child_name, child_schema in parent["properties"].items():
        for ck in _schema_node_keys(child_schema):
            if ck.lower() == target_snake or _to_snake(ck) == target_snake:
                return f"{child_name}.{ck}"
    return None


def _extra_forbidden_hint(
    operation: cat.Operation,
    surface: cat.Surface,
    loc: Sequence[str | int],
    norm: Sequence[str],
) -> tuple[str, bool]:
    bad_key = str(loc[-1]) if loc else ""
    valid_keys = _valid_keys_for_path(operation, loc)
    if len(norm) == 1 and bad_key in ("provider", "providers"):
        hint = (
            'use routing={"mode":"require"|"prefer","providers":[...]}'
            if surface == "mcp"
            else "use --routing-mode require|prefer --provider <id>"
        )
        return hint, False
    if len(norm) == 1 and bad_key in ("recency", "freshness", "time_range", "formats", "topic"):
        return "pass provider-specific knobs under providerOptions", True
    if len(norm) == 2 and norm[0] in ("providerOptions", "provider_options"):
        valid_list = ", ".join(cat.valid_provider_ids(operation))
        other_op: cat.Operation = "fetch" if operation == "search" else "search"
        extra = (
            f" ({redact_secrets(bad_key)!r} supports '{other_op}', not '{operation}')"
            if bad_key in cat.valid_provider_ids(other_op)
            else ""
        )
        return f"valid providers: {valid_list}{extra}", True
    if (suggestion := _suggest_key(bad_key, valid_keys)) is not None:
        return f"did you mean {suggestion!r}?", False
    if (nested := _find_nested_key_path(operation, loc, bad_key)) is not None:
        prov_prefix = (
            f"{norm[1]}."
            if len(norm) >= 2 and norm[0] in ("providerOptions", "provider_options")
            else ""
        )
        return f"belongs under '{prov_prefix}{nested}'", False
    if valid_keys and len(valid_keys) <= 12:
        return f"valid keys: {', '.join(valid_keys)}", False
    return "", False


def _discovery_hint_line(
    operation: cat.Operation, surface: cat.Surface, providers: Sequence[str]
) -> str:
    unique_provs = list(dict.fromkeys(providers))
    prov_arg = unique_provs[0] if len(unique_provs) == 1 else None
    if surface == "mcp":
        if prov_arg:
            return (
                f"Hint: call describe_provider_options("
                f"operation={operation!r}, provider={prov_arg!r})."
            )
        return (
            f"Hint: call describe_provider_options(operation={operation!r}) "
            "for valid providers/keys."
        )
    if prov_arg:
        return f"Hint: run 'polyweb options {operation} {prov_arg}'."
    return f"Hint: run 'polyweb options {operation}'."


def format_request_validation_error(
    exc: ValidationError,
    *,
    operation: cat.Operation,
    surface: cat.Surface,
) -> str:
    """Format a Pydantic ``ValidationError`` into a concise, secret-safe, self-correcting hint."""

    errors = exc.errors(include_url=False, include_input=False)
    lines: list[str] = []
    discovered_providers: list[str] = []
    saw_provider_options = False
    valid_provs = cat.valid_provider_ids(operation)

    for err in errors[:5]:
        loc = err.get("loc", ())
        path = ".".join(redact_secrets(str(p)) for p in loc)
        err_type = str(err.get("type", ""))
        if surface == "mcp" and loc == ("request",) and err_type == "missing":
            sample = (
                '{"request": {"query": "..."}}'
                if operation == "search"
                else '{"request": {"url": "https://example.com"}}'
            )
            lines.append(f"request: required wrapper missing; pass {sample}")
            continue
        loc_strs = [str(p) for p in loc]
        norm = loc_strs[1:] if loc_strs and loc_strs[0] == "request" else loc_strs
        if norm and norm[0] in ("providerOptions", "provider_options"):
            saw_provider_options = True
            if len(norm) >= 2 and norm[1] in valid_provs:
                discovered_providers.append(norm[1])
        if err_type == "extra_forbidden":
            hint, mark_po = _extra_forbidden_hint(operation, surface, loc, norm)
            saw_provider_options = saw_provider_options or mark_po
            suffix = f" ({hint})" if hint else ""
            lines.append(f"{path}: extra_forbidden{suffix}")
        else:
            cleaned_msg = str(err.get("msg", "invalid value")).removeprefix("Value error, ")
            lines.append(f"{path}: {cleaned_msg}" if path else cleaned_msg)

    if len(errors) > 5:
        lines.append(f"...and {len(errors) - 5} more validation error(s)")
    if saw_provider_options:
        lines.append(_discovery_hint_line(operation, surface, discovered_providers))
    return redact_secrets("; ".join(lines) or "invalid request")


__all__ = ["format_request_validation_error", "render_provider_options_text"]
