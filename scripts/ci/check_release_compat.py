#!/usr/bin/env python3
"""PR Release compatibility checks: PR declaration, heuristic OpenAPI/MCP diffs, and migrations."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
VALID_IMPACTS = frozenset({"none", "fix", "feature", "breaking"})
VALID_SURFACES = frozenset(
    {"dashboard", "rest_api", "mcp", "database", "configuration", "docs", "none"}
)
PUBLIC_REST_PREFIXES = ("/search", "/fetch", "/api/v1/")
MIGRATIONS_PREFIX = "src/polyweb/persistence/migrations/versions/"


@dataclass(frozen=True)
class PrDeclaration:
    release_impact: str
    affected_surfaces: frozenset[str]
    upgrade_and_docs_impact: str


def parse_pr_declaration(body: str) -> tuple[PrDeclaration | None, list[str]]:
    """Parse required release-impact fields from a PR body."""

    errors: list[str] = []
    impact_match = re.search(r"(?im)^\s*[-*]?\s*Release impact:\s*`?([a-z]+)`?\s*$", body)
    surfaces_match = re.search(r"(?im)^\s*[-*]?\s*Affected surfaces:\s*(.+?)\s*$", body)
    upgrade_match = re.search(r"(?im)^\s*[-*]?\s*Upgrade and docs impact:\s*(.+?)\s*$", body)

    if impact_match is None:
        errors.append("PR body is missing `Release impact: none|fix|feature|breaking`")
        impact = ""
    else:
        impact = impact_match.group(1).strip().lower()
        if impact not in VALID_IMPACTS:
            errors.append(
                f"invalid Release impact {impact!r}; expected one of {sorted(VALID_IMPACTS)}"
            )

    surfaces: set[str] = set()
    if surfaces_match is None:
        errors.append("PR body is missing `Affected surfaces: ...`")
    else:
        raw_tokens = re.split(r"[,\s]+", surfaces_match.group(1).replace("`", "").strip().lower())
        for token in raw_tokens:
            if not token:
                continue
            if token not in VALID_SURFACES:
                errors.append(
                    f"unknown affected surface {token!r}; valid: {sorted(VALID_SURFACES)}"
                )
            else:
                surfaces.add(token)
        if not surfaces:
            errors.append("Affected surfaces must list at least one surface or `none`")

    if upgrade_match is None or not upgrade_match.group(1).strip():
        errors.append("PR body is missing `Upgrade and docs impact: ...` (use `none` if N/A)")
        upgrade_text = ""
    else:
        upgrade_text = upgrade_match.group(1).strip()

    if errors:
        return None, errors
    return PrDeclaration(impact, frozenset(surfaces), upgrade_text), []


def _is_public_rest_path(path: str) -> bool:
    return any(path == prefix or path.startswith(prefix) for prefix in PUBLIC_REST_PREFIXES)


def _resolve_schema(doc: dict[str, Any], schema: Any) -> dict[str, Any]:
    if not isinstance(schema, dict):
        return {}
    ref = schema.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/components/schemas/"):
        name = ref.removeprefix("#/components/schemas/")
        resolved = doc.get("components", {}).get("schemas", {}).get(name)
        return resolved if isinstance(resolved, dict) else {}
    return schema


def _json_schema(doc: dict[str, Any], content_holder: Any) -> dict[str, Any]:
    if not isinstance(content_holder, dict):
        return {}
    content = content_holder.get("content", {})
    if not isinstance(content, dict):
        return {}
    app_json = content.get("application/json", {})
    if not isinstance(app_json, dict):
        return {}
    return _resolve_schema(doc, app_json.get("schema"))


def _compare_operation(
    path: str,
    method: str,
    base: dict[str, Any],
    head: dict[str, Any],
    base_op: dict[str, Any],
    head_op: dict[str, Any],
) -> list[str]:
    findings: list[str] = []
    base_req = _json_schema(base, base_op.get("requestBody"))
    head_req = _json_schema(head, head_op.get("requestBody"))
    new_required = set(head_req.get("required", [])) - set(base_req.get("required", []))
    if new_required:
        findings.append(
            f"REST breaking: {method.upper()} {path} added required request field(s): "
            f"{sorted(new_required)}"
        )
    base_responses = base_op.get("responses", {})
    head_responses = head_op.get("responses", {})
    for status_code in sorted(code for code in base_responses if str(code).startswith("2")):
        base_resp = _json_schema(base, base_responses.get(status_code))
        head_resp = _json_schema(head, head_responses.get(status_code))
        base_props = base_resp.get("properties", {})
        head_props = head_resp.get("properties", {})
        removed_props = set(base_props) - set(head_props)
        if removed_props:
            findings.append(
                f"REST breaking: {method.upper()} {path} ({status_code}) removed "
                f"response field(s): {sorted(removed_props)}"
            )
        for prop_name in sorted(set(base_props) & set(head_props)):
            b_type = _resolve_schema(base, base_props[prop_name]).get("type")
            h_type = _resolve_schema(head, head_props[prop_name]).get("type")
            if b_type and h_type and b_type != h_type:
                findings.append(
                    f"REST breaking: {method.upper()} {path} ({status_code}) changed "
                    f"response field {prop_name!r} type from {b_type!r} to {h_type!r}"
                )
    return findings


def compare_openapi(base: dict[str, Any], head: dict[str, Any]) -> list[str]:
    """Heuristic REST API compatibility diff across public routes and 2xx responses."""

    findings: list[str] = []
    base_paths: dict[str, Any] = base.get("paths", {})
    head_paths: dict[str, Any] = head.get("paths", {})

    for path, methods in sorted(base_paths.items()):
        if not _is_public_rest_path(path) or not isinstance(methods, dict):
            continue
        if path not in head_paths:
            findings.append(f"REST breaking: removed route {path}")
            continue
        head_methods = head_paths[path]
        for method, base_op in sorted(methods.items()):
            if method.lower() not in {"get", "post", "put", "patch", "delete"}:
                continue
            if method not in head_methods:
                findings.append(f"REST breaking: removed operation {method.upper()} {path}")
                continue
            findings.extend(
                _compare_operation(path, method, base, head, base_op, head_methods[method])
            )
    return findings


def compare_mcp_schemas(
    base_tools: dict[str, dict[str, Any]], head_tools: dict[str, dict[str, Any]]
) -> list[str]:
    """Return breaking MCP tool contract findings between base and head schemas."""

    findings: list[str] = []
    for tool_name, base_schema in sorted(base_tools.items()):
        if tool_name not in head_tools:
            findings.append(f"MCP breaking: removed tool {tool_name!r}")
            continue
        head_schema = head_tools[tool_name]
        base_req = set(base_schema.get("required", []))
        head_req = set(head_schema.get("required", []))
        added_req = head_req - base_req
        if added_req:
            findings.append(
                f"MCP breaking: tool {tool_name!r} added required input field(s): "
                f"{sorted(added_req)}"
            )
        base_props = base_schema.get("properties", {})
        head_props = head_schema.get("properties", {})
        removed_props = set(base_props) - set(head_props)
        if removed_props:
            findings.append(
                f"MCP breaking: tool {tool_name!r} removed input property(ies): "
                f"{sorted(removed_props)}"
            )
    return findings


def check_migration_immutability(
    changed_statuses: Sequence[tuple[str, str]],
) -> list[str]:
    """Reject edits or deletions to already-published Alembic revision files.

    ``changed_statuses`` is a sequence of ``(git_status_letter, posix_path)`` pairs
    such as ``("M", "src/polyweb/persistence/migrations/versions/0001_alpha_baseline.py")``.
    New revision files (status ``A``) are permitted.
    """

    findings: list[str] = []
    for status, raw_path in changed_statuses:
        path = raw_path.replace("\\", "/")
        if not path.startswith(MIGRATIONS_PREFIX) or not path.endswith(".py"):
            continue
        if path.endswith("__init__.py"):
            continue
        if status.upper() != "A":
            findings.append(
                f"Database breaking: published migration {path} was modified/deleted "
                f"(git status {status}); Alembic revisions are append-only."
            )
    return findings


def export_current_openapi() -> dict[str, Any]:
    """Export the live FastAPI OpenAPI document without starting any server."""

    from polyweb.routers.api import create_app

    return create_app([]).openapi()


def export_current_mcp_schemas() -> dict[str, dict[str, Any]]:
    """Export advertised MCP tool input schemas from ``create_server``."""

    import asyncio

    from polyweb.mcp.server import create_server

    server = create_server([])
    tools = asyncio.run(server.list_tools())
    return {tool.name: dict(tool.inputSchema) for tool in tools}


def _git_diff_statuses(base_ref: str, head_ref: str, root: Path) -> list[tuple[str, str]]:
    proc = subprocess.run(
        ["git", "diff", "--name-status", f"{base_ref}...{head_ref}"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    )
    entries: list[tuple[str, str]] = []
    for line in proc.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            entries.append((parts[0][0], parts[-1]))
    return entries


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    exp_api = sub.add_parser("export-openapi")
    exp_api.add_argument("--out", type=Path, required=True)

    exp_mcp = sub.add_parser("export-mcp")
    exp_mcp.add_argument("--out", type=Path, required=True)

    cmp_cmd = sub.add_parser("compare")
    cmp_cmd.add_argument("--base-openapi", type=Path, required=True)
    cmp_cmd.add_argument("--head-openapi", type=Path, required=True)
    cmp_cmd.add_argument("--base-mcp", type=Path, required=True)
    cmp_cmd.add_argument("--head-mcp", type=Path, required=True)
    cmp_cmd.add_argument("--pr-body-file", type=Path, default=None)
    cmp_cmd.add_argument("--base-ref", default="origin/main")
    cmp_cmd.add_argument("--head-ref", default="HEAD")
    cmp_cmd.add_argument("--breaking-approved", action="store_true")

    args = parser.parse_args(argv)
    if args.command == "export-openapi":
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(export_current_openapi(), indent=2) + "\n", encoding="utf-8")
        return 0
    if args.command == "export-mcp":
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(
            json.dumps(export_current_mcp_schemas(), indent=2) + "\n", encoding="utf-8"
        )
        return 0

    errors: list[str] = []
    declaration: PrDeclaration | None = None
    if args.pr_body_file is not None and args.pr_body_file.is_file():
        declaration, decl_errors = parse_pr_declaration(
            args.pr_body_file.read_text(encoding="utf-8")
        )
        errors.extend(decl_errors)

    changed_statuses = _git_diff_statuses(args.base_ref, args.head_ref, ROOT)
    errors.extend(check_migration_immutability(changed_statuses))
    breaking_findings: list[str] = []
    breaking_findings.extend(
        compare_openapi(
            json.loads(args.base_openapi.read_text(encoding="utf-8")),
            json.loads(args.head_openapi.read_text(encoding="utf-8")),
        )
    )
    breaking_findings.extend(
        compare_mcp_schemas(
            json.loads(args.base_mcp.read_text(encoding="utf-8")),
            json.loads(args.head_mcp.read_text(encoding="utf-8")),
        )
    )

    if breaking_findings:
        if declaration is None or declaration.release_impact != "breaking":
            errors.append(
                "Undeclared breaking change detected; set `Release impact: breaking`, "
                "document upgrade steps, and obtain maintainer approval:"
            )
            errors.extend(breaking_findings)
        elif not args.breaking_approved:
            errors.append(
                "Breaking change declared but missing maintainer approval (`--breaking-approved`):"
            )
            errors.extend(breaking_findings)
        else:
            print("Breaking changes explicitly declared and maintainer-approved:")
            for item in breaking_findings:
                print(f"  - {item}")

    if errors:
        for err in errors:
            print(f"release-compat: {err}", file=sys.stderr)
        return 1
    print("release-compat: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
