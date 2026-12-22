"""On-demand command catalog and compact JSON Schema introspection for ``polyweb-admin``."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Final

from pydantic import BaseModel

from polyweb.infrastructure.schema_compact import compact_json_schema

DESTRUCTIVE_COMMANDS: Final[frozenset[str]] = frozenset(
    {
        "auth delete",
        "projects archive",
        "projects transfer-owner",
        "members remove",
        "api-keys rotate",
        "api-keys revoke",
        "vault keys rotate",
        "vault keys delete",
        "vault oauth disconnect",
        "pools delete",
        "pools unassign",
        "providers reset-breaker",
        "manual-quota delete",
        "settings copy-apply",
        "retention run",
        "system update-start",
    }
)
_GLOBAL_FLAGS: Final[frozenset[str]] = frozenset(
    (
        "--api-url",
        "--profile",
        "--allow-insecure-http",
        "--output",
        "--json",
        "--compact",
        "--timeout",
        "--schema",
    )
)
_OUTPUT_FORMATS: Final[frozenset[str]] = frozenset({"text", "json", "compact"})
_MAX_INCLUDE_SCHEMAS: Final[int] = 12
_CACHE_SECRETS: Final[frozenset[str]] = frozenset(
    {"qdrant_api_key", "embedding_api_key", "rerank_api_key", "classifier_api_key"}
)
_PROJ_CACHE_SECRETS: Final[frozenset[str]] = frozenset({"rerank_api_key", "classifier_api_key"})
_LITERAL_KEYS: Final[frozenset[str]] = frozenset(
    {"default", "const", "enum", "examples", "required", "dependentRequired"}
)
_SCHEMA_LIST_KEYS: Final[frozenset[str]] = frozenset({"anyOf", "oneOf", "allOf", "prefixItems"})
_SUBSCHEMA_KEYS: Final[frozenset[str]] = frozenset(
    {"items", "additionalProperties", "not", "if", "then", "else", "contains"}
)
BODY_COMMANDS: Final[frozenset[str]] = frozenset(
    {
        "members bulk-update",
        "providers update",
        "routing set",
        "manual-quota set",
        "limits update",
        "limits set-budget",
        "settings system-set",
        "settings project-set",
        "settings copy-preview",
        "settings copy-apply",
        "cache config-set",
        "cache test-connection",
        "cache project-models-set",
        "cache project-models-test",
        "models set",
        "models project-set",
        "models test",
    }
)


@dataclass(frozen=True, slots=True)
class _BodySpec:
    model: type[BaseModel]
    drop_top: frozenset[str] = frozenset()
    drop_nested: frozenset[str] = frozenset()


@lru_cache(maxsize=1)
def _body_specs() -> dict[str, _BodySpec]:
    from polyweb.configuration import provider_config as pcfg
    from polyweb.models import (
        cache_admin as ca,
    )
    from polyweb.models import (
        contracts as mc,
    )
    from polyweb.models import (
        model_discovery as md,
    )
    from polyweb.models import (
        model_registry as mr,
    )
    from polyweb.models import (
        projects as mp,
    )
    from polyweb.models import (
        provider_limits as ml,
    )
    from polyweb.models import (
        quota_api as mq,
    )
    from polyweb.models import (
        settings as ms,
    )

    return {
        "members bulk-update": _BodySpec(mp.ProjectMembersBulkUpdate),
        "providers update": _BodySpec(pcfg.ProviderConfigUpdate, drop_top=frozenset({"priority"})),
        "routing set": _BodySpec(mc.RoutingConfigUpdate),
        "manual-quota set": _BodySpec(mc.ManualQuotaUpdate),
        "limits update": _BodySpec(
            ml.LimitRecordUpdate, drop_top=frozenset({"provider", "operation", "auth_mode"})
        ),
        "limits set-budget": _BodySpec(mq.USDBudgetPayload),
        "settings system-set": _BodySpec(ms.SystemSettingsUpdate),
        "settings project-set": _BodySpec(ms.ProjectSettingsUpdate),
        "settings copy-preview": _BodySpec(ms.SettingsCopyRequest),
        "settings copy-apply": _BodySpec(ms.SettingsCopyRequest),
        "cache config-set": _BodySpec(ca.CacheSystemConfigUpdate, drop_top=_CACHE_SECRETS),
        "cache test-connection": _BodySpec(
            ca.CacheConnectionTestRequest, drop_top=_CACHE_SECRETS | {"target"}
        ),
        "cache project-models-set": _BodySpec(
            ca.ProjectCacheModelsUpdate, drop_top=_PROJ_CACHE_SECRETS
        ),
        "cache project-models-test": _BodySpec(
            ca.ProjectCacheModelProbeRequest, drop_top=_PROJ_CACHE_SECRETS | {"target"}
        ),
        "models set": _BodySpec(mr.SystemModelsConfigUpdate, drop_nested=frozenset({"api_key"})),
        "models project-set": _BodySpec(
            mr.ProjectModelsOverrideUpdate, drop_nested=frozenset({"api_key"})
        ),
        "models test": _BodySpec(
            md.ModelConnectionTestRequest, drop_top=frozenset({"api_key", "capability"})
        ),
    }


def _strip_fields(
    node: Any, *, drop_top: frozenset[str], drop_nested: frozenset[str], root: bool
) -> Any:
    if not isinstance(node, dict):
        return node
    drop = (drop_top | drop_nested) if root else drop_nested
    out: dict[str, Any] = {}
    for k, v in node.items():
        if k == "properties" and isinstance(v, dict):
            out[k] = {
                pk: _strip_fields(pv, drop_top=frozenset(), drop_nested=drop_nested, root=False)
                for pk, pv in v.items()
                if pk not in drop
            }
        elif k == "required" and isinstance(v, list):
            if kept := [r for r in v if r not in drop]:
                out[k] = kept
        elif k in _LITERAL_KEYS:
            out[k] = v
        elif k in _SCHEMA_LIST_KEYS and isinstance(v, list):
            out[k] = [
                _strip_fields(i, drop_top=frozenset(), drop_nested=drop_nested, root=False)
                for i in v
            ]
        elif k in _SUBSCHEMA_KEYS and isinstance(v, dict):
            out[k] = _strip_fields(v, drop_top=frozenset(), drop_nested=drop_nested, root=False)
        else:
            out[k] = v
    return out


def _subparsers_map(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    for act in parser._actions:
        if isinstance(choices := getattr(act, "choices", None), dict):
            return {str(k): v for k, v in choices.items() if isinstance(v, argparse.ArgumentParser)}
    return {}


def _subparser_helps(parser: argparse.ArgumentParser) -> dict[str, str]:
    for act in parser._actions:
        if isinstance(getattr(act, "choices", None), dict):
            return {
                str(ca.dest): str(ca.help)
                for ca in getattr(act, "_choices_actions", ())
                if isinstance(getattr(ca, "help", None), str)
            }
    return {}


def _parser_options(parser: argparse.ArgumentParser) -> dict[str, bool]:
    opts: dict[str, bool] = {}
    for act in parser._actions:
        if act.option_strings:
            takes_val = act.nargs != 0
            for flag in act.option_strings:
                opts[flag] = takes_val
    return opts


def tidy_parser_help(parser: argparse.ArgumentParser, path: tuple[str, ...] = ()) -> None:
    """Suppress repeated global flags on subcommands and highlight destructive/body flags."""
    key = " ".join(path)
    if path:
        for act in parser._actions:
            opts = set(act.option_strings)
            if opts & _GLOBAL_FLAGS:
                act.help = argparse.SUPPRESS
            elif opts & {"-y", "--yes"}:
                act.help = (
                    "Confirm destructive action"
                    if key in DESTRUCTIVE_COMMANDS
                    else argparse.SUPPRESS
                )
            elif opts & {"--body", "--changes"} and not act.help:
                act.help = "JSON payload (use --schema to inspect fields)"
    for name, sub in _subparsers_map(parser).items():
        tidy_parser_help(sub, (*path, name))


def _load_body_schema(cmd_key: str) -> dict[str, Any] | None:
    if (spec := _body_specs().get(cmd_key)) is None:
        return None
    raw = compact_json_schema(spec.model.model_json_schema(), inline_refs=True)
    if not spec.drop_top and not spec.drop_nested:
        return raw
    stripped = _strip_fields(raw, drop_top=spec.drop_top, drop_nested=spec.drop_nested, root=True)
    return stripped if isinstance(stripped, dict) else raw


def _action_spec(act: argparse.Action) -> dict[str, Any]:
    item: dict[str, Any] = {
        "name": "/".join(act.option_strings) if act.option_strings else act.dest
    }
    if act.required:
        item["required"] = True
    if act.choices is not None:
        item["choices"] = list(act.choices)
    if act.help and act.help is not argparse.SUPPRESS:
        item["help"] = act.help
    return item


def _describe_leaf(
    parser: argparse.ArgumentParser, cmd_key: str, *, with_schema: bool
) -> dict[str, Any]:
    pos, opts, skip = (
        list[dict[str, Any]](),
        list[dict[str, Any]](),
        _GLOBAL_FLAGS | {"-y", "--yes"},
    )
    for act in parser._actions:
        if act.dest == "help" or isinstance(getattr(act, "choices", None), dict):
            continue
        if not (set(act.option_strings) & skip):
            (opts if act.option_strings else pos).append(_action_spec(act))
    out: dict[str, Any] = {"command": cmd_key}
    if cmd_key in DESTRUCTIVE_COMMANDS:
        out |= {"destructive": True, "confirm_flag": "--yes"}
    if pos:
        out["args"] = pos
    if opts:
        out["options"] = opts
    if cmd_key in BODY_COMMANDS:
        out["has_body"] = True
        if with_schema and (bs := _load_body_schema(cmd_key)) is not None:
            out["body_schema"] = bs
    return out


def _collect_leaves(
    parser: argparse.ArgumentParser, path: tuple[str, ...] = (), help_trail: str = ""
) -> list[tuple[str, argparse.ArgumentParser, str]]:
    if not (subs := _subparsers_map(parser)):
        return [(" ".join(path), parser, help_trail)] if path else []
    helps = _subparser_helps(parser)
    out: list[tuple[str, argparse.ArgumentParser, str]] = []
    for name, sub in subs.items():
        if not (path == () and name == "describe"):
            trail = f"{help_trail} {helps.get(name, '')}".strip()
            out.extend(_collect_leaves(sub, (*path, name), trail))
    return out


def _leaf_blob(parser: argparse.ArgumentParser, cmd_key: str, help_trail: str) -> str:
    parts = [cmd_key, help_trail]
    skip = _GLOBAL_FLAGS | {"-y", "--yes"}
    for act in parser._actions:
        if act.dest == "help" or set(act.option_strings) & skip:
            continue
        parts.extend(act.option_strings or [act.dest])
        if isinstance(act.help, str) and act.help is not argparse.SUPPRESS:
            parts.append(act.help)
    return " ".join(parts).casefold()


def _match_query(
    leaves: list[tuple[str, argparse.ArgumentParser, str]], query: str
) -> list[tuple[str, argparse.ArgumentParser, str]]:
    toks = [t for t in query.casefold().split() if t]
    if not toks:
        return leaves
    indexed = [(_leaf_blob(p, k, h), (k, p, h)) for k, p, h in leaves]
    if exact := [item for blob, item in indexed if all(t in blob for t in toks)]:
        return exact
    scored = [(sum(t in blob for t in toks), item) for blob, item in indexed]
    return [item for sc, item in sorted(scored, key=lambda x: (-x[0], x[1][0])) if sc > 0]


def describe_commands(
    root: argparse.ArgumentParser,
    path: list[str],
    *,
    query: str | None = None,
    include_schema: bool = False,
) -> dict[str, Any]:
    """Return a compact command index or full schema description for ``path``."""
    node, matched = root, list[str]()
    for seg in path:
        if seg not in (subs := _subparsers_map(node)):
            where = f" under '{' '.join(matched)}'" if matched else ""
            raise ValueError(f"unknown command path{where}")
        matched.append(seg)
        node = subs[seg]
    if path and not _subparsers_map(node):
        return _describe_leaf(node, " ".join(path), with_schema=True)
    leaves = _collect_leaves(node, tuple(path))
    if query:
        leaves = _match_query(leaves, query)
    if include_schema:
        trunc = len(leaves) > _MAX_INCLUDE_SCHEMAS
        shown = leaves[:_MAX_INCLUDE_SCHEMAS] if trunc else leaves
        out: dict[str, Any] = {
            "count": len(leaves),
            "commands": [_describe_leaf(p, k, with_schema=True) for k, p, _ in shown],
        }
        if trunc:
            out |= {
                "truncated": True,
                "hint": "Filter by command path (e.g. describe settings) or --query.",
            }
        return out
    rows = [
        {"command": k}
        | ({"destructive": True} if k in DESTRUCTIVE_COMMANDS else {})
        | ({"has_body": True} if k in BODY_COMMANDS else {})
        for k, _, _ in leaves
    ]
    return {"count": len(rows), "commands": rows}


def _consume_flag(
    pre: list[str], idx: int, opts: dict[str, bool]
) -> tuple[int, bool, bool, str | None]:
    tok = pre[idx]
    flag, eq, val = tok.partition("=")
    if flag not in opts:
        return idx + 1, False, True, None
    takes_val = opts[flag]
    if not takes_val:
        return (
            idx + 1,
            flag == "--schema",
            bool(eq),
            flag if flag in {"--json", "--compact"} else None,
        )
    if not eq:
        if idx + 1 >= len(pre):
            return idx + 1, False, True, None
        idx += 1
        val = pre[idx]
    bad = flag == "--output" and val not in _OUTPUT_FORMATS
    return idx + 1, False, bad, "--output" if flag == "--output" else None


def extract_schema_path(root: argparse.ArgumentParser, raw_argv: list[str]) -> list[str] | None:
    """If ``--schema`` appears before ``--``, validate flags and return command path tokens."""
    pre = raw_argv[: raw_argv.index("--")] if "--" in raw_argv else raw_argv
    if "--schema" not in pre or "-h" in pre or "--help" in pre:
        return None
    node, path, at_leaf = root, list[str](), False
    saw_schema, bad_args, fmt_flags, idx = False, False, set[str](), 0
    while idx < len(pre):
        tok = pre[idx]
        if tok.startswith("-"):
            idx, is_sc, bad, fmt_f = _consume_flag(pre, idx, _parser_options(node))
            saw_schema = saw_schema or is_sc
            bad_args = bad_args or bad
            if fmt_f:
                fmt_flags.add(fmt_f)
            continue
        idx += 1
        if not path and tok == "describe":
            return None
        if not at_leaf and (subs := _subparsers_map(node)):
            path.append(tok)
            if tok in subs:
                node = subs[tok]
                at_leaf = not _subparsers_map(node)
            else:
                at_leaf = True
    if not saw_schema:
        return None
    if bad_args or len(fmt_flags) > 1:
        raise ValueError("invalid command arguments")
    return path
