"""Pure JSON Schema reference inlining and compaction for MCP, services, and CLI."""

from __future__ import annotations

import inspect
from typing import Any, Final

_SCHEMA_MAP_KEYS: Final[frozenset[str]] = frozenset(
    {"properties", "patternProperties", "$defs", "definitions", "dependentSchemas"}
)
_SCHEMA_LIST_KEYS: Final[frozenset[str]] = frozenset({"anyOf", "oneOf", "allOf", "prefixItems"})
_SUBSCHEMA_KEYS: Final[frozenset[str]] = frozenset(
    {
        "items",
        "additionalProperties",
        "not",
        "if",
        "then",
        "else",
        "contains",
        "propertyNames",
        "unevaluatedProperties",
        "unevaluatedItems",
    }
)
_LITERAL_KEYS: Final[frozenset[str]] = frozenset(
    {"default", "const", "enum", "examples", "required", "dependentRequired"}
)


def _inline_items(
    node: dict[str, Any],
    defs: dict[str, Any],
    seen: frozenset[str],
    *,
    skip: frozenset[str],
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in node.items():
        if k in skip:
            continue
        if k in _LITERAL_KEYS:
            out[k] = v
        elif k in _SCHEMA_MAP_KEYS and isinstance(v, dict):
            out[k] = {pk: _inline_node(pv, defs, seen) for pk, pv in v.items()}
        else:
            out[k] = _inline_node(v, defs, seen)
    return out


def _inline_node(node: Any, defs: dict[str, Any], seen: frozenset[str]) -> Any:
    if not isinstance(node, dict):
        return [_inline_node(i, defs, seen) for i in node] if isinstance(node, list) else node
    if "$ref" not in node:
        return _inline_items(node, defs, seen, skip=frozenset({"$defs"}))
    ref = node["$ref"]
    name = ref[8:] if isinstance(ref, str) and ref.startswith("#/$defs/") else ""
    if not name or name in seen or name not in defs:
        raise ValueError(f"invalid or recursive tool schema reference: {ref!r}")
    if not isinstance(target := _inline_node(defs[name], defs, seen | {name}), dict):
        raise ValueError(f"tool schema reference {ref} must resolve to an object")
    return target | _inline_items(node, defs, seen, skip=frozenset({"$ref", "$defs"}))


def inline_schema_refs(schema: dict[str, Any]) -> dict[str, Any]:
    """Inline local ``#/$defs/...`` references and remove ``$defs``."""
    if not isinstance(defs := schema.get("$defs", {}), dict):
        raise ValueError("tool schema $defs must be a JSON object")
    return dict(_inline_node(schema, defs, frozenset()))


def _strip_decimal_pattern(branch: Any) -> Any:
    if (
        isinstance(branch, dict)
        and branch.get("type") == "string"
        and isinstance(pat := branch.get("pattern"), str)
        and pat.startswith("^(?!^[-+.]*$)")
    ):
        return {k: v for k, v in branch.items() if k != "pattern"}
    return branch


def _flatten_string_enum_union(branches: list[Any]) -> dict[str, Any] | None:
    vals: list[str] = []
    for branch in branches:
        if not isinstance(branch, dict) or not (set(branch) <= {"enum", "const", "type"}):
            return None
        if branch.get("type") not in (None, "string"):
            return None
        if isinstance(enum := branch.get("enum"), list):
            if not all(isinstance(v, str) for v in enum):
                return None
            vals.extend(enum)
        elif "const" in branch:
            if not isinstance(branch["const"], str):
                return None
            vals.append(branch["const"])
        else:
            return None
    return {"type": "string", "enum": list(dict.fromkeys(vals))} if vals else None


def _with_null_type(raw_type: str | list[str]) -> list[str]:
    types = [raw_type] if isinstance(raw_type, str) else list(raw_type)
    return types if "null" in types else [*types, "null"]


def _make_nullable_schema(branch: dict[str, Any]) -> dict[str, Any] | None:
    raw_type = branch.get("type")
    if not (
        isinstance(raw_type, str)
        or (isinstance(raw_type, list) and all(isinstance(t, str) for t in raw_type))
    ):
        return None
    out = dict(branch)
    out["type"] = _with_null_type(raw_type)
    if "const" in out:
        val = out.pop("const")
        out["enum"] = [val] if val is None else [val, None]
    elif isinstance(enum := out.get("enum"), list):
        if None not in enum:
            out["enum"] = [*enum, None]
    return out


def _pure_type_union(branches: list[Any], *, has_null: bool) -> dict[str, Any] | None:
    types: list[str] = []
    for branch in branches:
        if not isinstance(branch, dict) or set(branch) != {"type"}:
            return None
        t = branch["type"]
        if not isinstance(t, str):
            return None
        if t not in types:
            types.append(t)
    if not types:
        return None
    if has_null and "null" not in types:
        types.append("null")
    return {"type": types[0] if len(types) == 1 else types}


def _simplify_any_of(node: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(branches := node.get("anyOf"), list):
        return node
    non_null = [b for b in branches if b != {"type": "null"}]
    has_null = len(non_null) < len(branches)
    cleaned = [_strip_decimal_pattern(b) for b in non_null]
    rest = {k: v for k, v in node.items() if k != "anyOf"}
    if not cleaned:
        return ({"type": "null"} | rest) if has_null else node
    if merged := _flatten_string_enum_union(cleaned):
        return ((_make_nullable_schema(merged) or merged) if has_null else merged) | rest
    if pure := _pure_type_union(cleaned, has_null=has_null):
        return pure | rest
    if (
        has_null
        and len(cleaned) == 1
        and isinstance(cleaned[0], dict)
        and (nullable := _make_nullable_schema(cleaned[0])) is not None
    ):
        return nullable | rest
    final = [*cleaned, {"type": "null"}] if has_null else cleaned
    return rest | (final[0] if len(final) == 1 and isinstance(final[0], dict) else {"anyOf": final})


def _compact_schema(node: Any, *, drop_object_defaults: bool) -> Any:
    if not isinstance(node, dict):
        return node
    out: dict[str, Any] = {}
    for k, v in node.items():
        if k == "title":
            continue
        if k == "default" and (v is None or (drop_object_defaults and isinstance(v, dict))):
            continue
        if k in _LITERAL_KEYS:
            out[k] = v
        elif k == "description" and isinstance(v, str):
            out[k] = inspect.cleandoc(v)
        elif k in _SCHEMA_MAP_KEYS and isinstance(v, dict):
            out[k] = {
                pk: _compact_schema(pv, drop_object_defaults=drop_object_defaults)
                for pk, pv in v.items()
            }
        elif k in _SCHEMA_LIST_KEYS and isinstance(v, list):
            out[k] = [
                _compact_schema(item, drop_object_defaults=drop_object_defaults) for item in v
            ]
        elif k in _SUBSCHEMA_KEYS and isinstance(v, dict):
            out[k] = _compact_schema(v, drop_object_defaults=drop_object_defaults)
        else:
            out[k] = v
    return _simplify_any_of(out) if "anyOf" in out else out


def compact_json_schema(
    schema: dict[str, Any], *, inline_refs: bool = True, drop_object_defaults: bool = False
) -> dict[str, Any]:
    """Strip Pydantic JSON Schema boilerplate while emitting valid Draft 2020-12 / Draft 7."""
    base = inline_schema_refs(schema) if inline_refs else schema
    compacted = _compact_schema(base, drop_object_defaults=drop_object_defaults)
    return compacted if isinstance(compacted, dict) else dict(base)
