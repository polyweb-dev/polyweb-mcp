#!/usr/bin/env python3
"""Fetch reusable Gitea coverage artifacts for incremental code-quality-crap runs.

Restores passing coverage matching CI_COMMIT_SHA or .git/index tree_hashes into the
workspace and writes test_reports/crap/coverage-sources.json. Exits 0 so cache misses
fall back to fresh runs. Controls: CRAP_FULL=true, CRAP_SCOPE=backend|ui|provider-mock|all.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import fetch_baseline
import upload_gitea

ALL_SCOPES = ("backend", "ui", "provider-mock")
SOURCES_PATH = Path("test_reports/crap/coverage-sources.json")
# Range reads inspect only the ZIP central directory + ci-metadata.json on misses,
# so scanning 48 suite / 24 CRAP versions takes seconds and survives multi-PR bursts.
MAX_SCANNED_SUITE, MAX_SCANNED_CRAP = 48, 24
_CRAP_PKG = "polyweb-code-quality-crap"


@dataclass(frozen=True)
class SuiteSpec:
    name: str
    scope: str
    member: str
    packages: tuple[str, ...]
    extra_dest: str | None = None


SUITES: tuple[SuiteSpec, ...] = (
    SuiteSpec(
        "backend_unit",
        "backend",
        "coverage/backend/unit/coverage.sqlite",
        ("polyweb-api-unit", _CRAP_PKG),
    ),
    SuiteSpec(
        "backend_integration",
        "backend",
        "coverage/backend/integration/coverage.sqlite",
        ("polyweb-api-integration", _CRAP_PKG),
    ),
    SuiteSpec("ui", "ui", "polyweb-ui/coverage/lcov.info", ("polyweb-ui-quality", _CRAP_PKG)),
    SuiteSpec(
        "provider_mock",
        "provider-mock",
        "coverage/backend/provider-mock/coverage.lcov",
        (_CRAP_PKG, "polyweb-provider-mock"),
        "polyweb-provider-mock/coverage/lcov.info",
    ),
)
_CRAP_BLOCKING = {
    "backend_unit": ("unit-tests",),
    "backend_integration": ("db-upgrade", "integration-tests"),
    "provider_mock": ("provider-mock-tests",),
}
_SUMMARY_CHECK = {
    "polyweb-api-unit": ("test_reports/lint/summary.txt", "pytest"),
    "polyweb-ui-quality": ("test_reports/lint/ui-summary.txt", "test-coverage"),
}


def parse_scopes(raw: str) -> tuple[str, ...]:
    """Parse CRAP_SCOPE into a canonical tuple of enabled scopes."""
    cleaned = raw.strip().lower()
    if not cleaned or cleaned == "all":
        return ALL_SCOPES
    chosen: set[str] = set()
    for token in (part.strip() for part in cleaned.split(",") if part.strip()):
        if token == "all":
            return ALL_SCOPES
        if token not in ALL_SCOPES:
            raise ValueError(f"Invalid CRAP_SCOPE token {token!r}")
        chosen.add(token)
    if not chosen:
        raise ValueError("CRAP_SCOPE selected no scopes")
    return tuple(scope for scope in ALL_SCOPES if scope in chosen)


def _failed_tokens(bundle: zipfile.ZipFile, member: str, prefix: str) -> set[str] | None:
    if member not in bundle.namelist():
        return None
    for row in bundle.read(member).decode("utf-8", "replace").splitlines():
        line = row.strip()
        if line.startswith(prefix):
            return set(line.removeprefix(prefix).split())
        if line.startswith(("All checks passed", "All stages passed")):
            return set()
    return None


def _ui_metrics_ok(bundle: zipfile.ZipFile) -> bool:
    try:
        metrics = json.loads(bundle.read("test_reports/ci-metrics/ui-coverage.json"))
    except (KeyError, ValueError):
        return False
    code = metrics.get("exit_status") if isinstance(metrics, dict) else None
    return type(code) is int and code == 0


def suite_passed(bundle: zipfile.ZipFile, package: str, suite_name: str, status: str) -> bool:
    """Return True when the suite that produced this bundle's coverage completed cleanly."""
    if status == "success":
        return True
    if package in _SUMMARY_CHECK:
        member, check_name = _SUMMARY_CHECK[package]
        failed = _failed_tokens(bundle, member, "Failed checks:")
        return failed is not None and check_name not in failed
    if package != _CRAP_PKG:
        return False
    failed = _failed_tokens(bundle, "test_reports/crap/summary.txt", "Failed stages:")
    if failed is None:
        return False
    if suite_name == "ui":
        return not any(item.startswith("ui-crap(no") for item in failed) and _ui_metrics_ok(bundle)
    blocking = _CRAP_BLOCKING.get(suite_name)
    return blocking is not None and not any(stage in failed for stage in blocking)


def _is_valid_payload(is_sqlite: bool, payload: bytes) -> bool:
    if not payload or len(payload) > fetch_baseline.MAX_REPORT_BYTES:
        return False
    if not is_sqlite:
        try:
            text = payload.decode("utf-8")
        except UnicodeDecodeError:
            return False
        return "SF:" in text and "end_of_record" in text
    with tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False) as temp:
        temp.write(payload)
        temp_path = Path(temp.name)
    try:
        return upload_gitea.is_valid_coverage_sqlite(temp_path)
    finally:
        temp_path.unlink(missing_ok=True)


def _extract_matching(
    bundle: zipfile.ZipFile, package: str, spec: SuiteSpec, commit_sha: str, tree_hash: str
) -> tuple[dict[str, Any], str, bytes] | None:
    try:
        if not {spec.member, "ci-metadata.json"} <= set(bundle.namelist()):
            return None
        meta = json.loads(bundle.read("ci-metadata.json"))
        if not isinstance(meta, dict):
            return None
        hashes, tree_key = meta.get("tree_hashes"), spec.scope.replace("-", "_")
        if commit_sha and str(meta.get("CI_COMMIT_SHA") or "").strip() == commit_sha:
            match = "commit"
        elif tree_hash and isinstance(hashes, dict) and hashes.get(tree_key) == tree_hash:
            match = "tree_hash"
        else:
            return None
        status = str(meta.get("CI_PIPELINE_STATUS") or "")
        if (
            not suite_passed(bundle, package, spec.name, status)
            or bundle.getinfo(spec.member).file_size > fetch_baseline.MAX_REPORT_BYTES
        ):
            return None
        payload = bundle.read(spec.member)
    except (zipfile.BadZipFile, ValueError, KeyError):
        return None
    return (
        (meta, match, payload)
        if _is_valid_payload(spec.member.endswith(".sqlite"), payload)
        else None
    )


def _write_atomic(dest: Path, payload: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as temp:
        temp.write(payload)
        temp_path = Path(temp.name)
    try:
        temp_path.replace(dest)
    except OSError:
        temp_path.unlink(missing_ok=True)
        raise


def _scan_package(
    package: str,
    specs: list[SuiteSpec],
    root: Path,
    commit_sha: str,
    hashes: dict[str, str],
    token: str,
    get: Callable[[str, str], bytes],
    suites: dict[str, dict[str, Any]],
    errors: dict[str, list[str]],
) -> None:
    pending = [spec for spec in specs if spec.name not in suites]
    if not pending:
        return
    limit = MAX_SCANNED_CRAP if package == _CRAP_PKG else MAX_SCANNED_SUITE
    try:
        for version, bundle in fetch_baseline.archive_bundles(package, None, token, get, limit):
            remaining: list[SuiteSpec] = []
            for spec in pending:
                tree_hash = hashes.get(spec.scope.replace("-", "_"), "")
                found = _extract_matching(bundle, package, spec, commit_sha, tree_hash)
                if found is None:
                    remaining.append(spec)
                    continue
                meta, match, payload = found
                dests = (spec.member, spec.extra_dest) if spec.extra_dest else (spec.member,)
                for rel in dests:
                    _write_atomic(root / rel, payload)
                suites[spec.name] = {
                    "reused": True,
                    "package": package,
                    "version": version,
                    "match": match,
                    "commit": str(meta.get("CI_COMMIT_SHA") or ""),
                    "branch": str(meta.get("CI_COMMIT_BRANCH") or ""),
                }
            pending = remaining
            if not pending:
                break
    except (fetch_baseline.GiteaError, OSError, ValueError) as error:
        for spec in pending:
            errors[spec.name].append(f"{package}: {error}")


def restore(
    root: Path,
    token: str,
    commit_sha: str,
    raw_scope: str,
    force_full: bool,
    get: Callable[[str, str], bytes] = fetch_baseline.gitea_get,
) -> dict[str, Any]:
    """Restore reusable coverage into ``root`` and return the provenance record."""
    try:
        enabled = parse_scopes(raw_scope)
    except ValueError as error:
        suites = {spec.name: {"reused": False, "reason": str(error)} for spec in SUITES}
        return {"commit": commit_sha, "scope": raw_scope, "error": str(error), "suites": suites}
    hashes = upload_gitea.tree_hashes(root)
    skip = "CRAP_FULL=true" if force_full else ("" if token else "GITEA_DOWNLOAD_TOKEN is missing")
    suites: dict[str, dict[str, Any]] = {}
    errors: dict[str, list[str]] = {spec.name: [] for spec in SUITES}
    active: list[SuiteSpec] = []
    for spec in SUITES:
        if spec.scope not in enabled:
            suites[spec.name] = {"reused": False, "skipped": True, "reason": "outside CRAP_SCOPE"}
        elif skip:
            suites[spec.name] = {"reused": False, "reason": skip}
        else:
            active.append(spec)

    # Check each suite's dedicated package first, then scan the shared CRAP package once
    # across all remaining suites, then fall back to provider-mock's dedicated package.
    package_order = (
        "polyweb-api-unit",
        "polyweb-api-integration",
        "polyweb-ui-quality",
        _CRAP_PKG,
        "polyweb-provider-mock",
    )
    for package in package_order:
        matching_specs = [spec for spec in active if package in spec.packages]
        if matching_specs:
            _scan_package(
                package, matching_specs, root, commit_sha, hashes, token, get, suites, errors
            )

    for spec in active:
        if spec.name not in suites:
            suites[spec.name] = {
                "reused": False,
                "reason": "; ".join(errors[spec.name]) or "no matching passing artifact",
            }
    ordered = {spec.name: suites[spec.name] for spec in SUITES}
    return {"commit": commit_sha, "scopes": list(enabled), "tree_hashes": hashes, "suites": ordered}


def main(argv: list[str] | None = None) -> int:
    if argv == ["--shell-scope"]:
        try:
            enabled = parse_scopes(os.environ.get("CRAP_SCOPE", "all"))
        except ValueError as error:
            print(str(error), file=sys.stderr)
            return 2
        for scope in ALL_SCOPES:
            print(f"scope_{scope.replace('-', '_')}={1 if scope in enabled else 0}")
        return 0
    if argv:
        print(__doc__, file=sys.stderr)
        return 2
    root = Path.cwd().resolve()
    record = restore(
        root,
        os.environ.pop("GITEA_DOWNLOAD_TOKEN", "").strip(),
        os.environ.get("CI_COMMIT_SHA", "").strip(),
        os.environ.get("CRAP_SCOPE", "all"),
        os.environ.get("CRAP_FULL", "").strip().lower() == "true",
    )
    try:
        _write_atomic(root / SOURCES_PATH, (json.dumps(record, indent=2) + "\n").encode("utf-8"))
    except OSError as error:
        print(f"Could not write {SOURCES_PATH}: {error}")
    print("CRAP coverage sources:")
    for name, entry in record.get("suites", {}).items():
        detail = (
            f"reused {entry['package']} {entry['version']} ({entry['match']})"
            if entry.get("reused")
            else f"{'skipped' if entry.get('skipped') else 'fresh'} ({entry['reason']})"
        )
        print(f"  {name}: {detail}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
