#!/usr/bin/env python3
"""Path-aware GitHub required-CI gate for Woodpecker suites (stdlib only)."""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

ROOT = Path(__file__).resolve().parents[2]
GATE_CONTEXT = "ci/required-woodpecker-suites"
OVERRIDE_LABEL = "ci-gate-override"
MAX_DESCRIPTION_LEN = 140
WOODPECKER_EVENTS: tuple[str, ...] = ("manual", "pull_request", "push")
MANUAL_ONLY_SUITES: frozenset[str] = frozenset({"api-live", "api-mutation", "ui-mutation"})
BACKEND_SUITES: tuple[str, ...] = ("api-unit", "api-integration", "api-bdd", "code-quality-crap")
UI_SUITES: tuple[str, ...] = ("ui-quality", "ui-bdd", "ui-bombadil", "code-quality-crap")
BACKEND_EXACT: frozenset[str] = frozenset({"pyproject.toml", "uv.lock", "scripts/crap_report.py"})
LATENCY_EXACT: frozenset[str] = frozenset(
    {
        "src/polyweb/services/resilience.py",
        "src/polyweb/infrastructure/resilience.py",
        "tests/bdd/features/routing_latency.feature",
    }
)
FORMAL_MANIFEST_REL = Path("formal/tla/manifest.json")
_REPO_ROOT = Path(__file__).resolve().parents[2]
_FORMAL_PATHS_CACHE: dict[Path, frozenset[str]] = {}


def _load_formal_watched_paths(root: Path | None = None) -> frozenset[str]:
    manifest = (root or ROOT) / FORMAL_MANIFEST_REL
    if not manifest.is_file():
        manifest = _REPO_ROOT / FORMAL_MANIFEST_REL
    if manifest in _FORMAL_PATHS_CACHE:
        return _FORMAL_PATHS_CACHE[manifest]
    if not manifest.is_file():
        raise FileNotFoundError(f"Missing formal manifest: {manifest}")
    raw = json.loads(manifest.read_text(encoding="utf-8"))
    paths = {str(p) for s in raw["models"].values() for p in s.get("covered_symbols", {})}
    paths.update(
        str(e["path"])
        for s in raw.get("governed_sinks", {}).values()
        for e in s.get("callers", ())
        if e.get("status") in {"modeled", "tracked_gap"}
    )
    return _FORMAL_PATHS_CACHE.setdefault(manifest, frozenset(paths))


_STATE_RANK: dict[str, int] = {"error": 1, "failure": 2, "pending": 3, "success": 4}
_NEXT_LINK_RE = re.compile(r'<([^>]+)>;\s*rel="next"')
_SHARD_NUM_RE = re.compile(r"^[1-9][0-9]*$")

GateState = Literal["success", "pending", "failure"]


@dataclass(frozen=True)
class GateDecision:
    state: GateState
    description: str
    required_suites: tuple[str, ...]


def _is_latency_path(path: str) -> bool:
    return (
        path in LATENCY_EXACT
        or path.startswith("tests/integration/latency/")
        or fnmatch.fnmatch(path, "src/polyweb/services/execution*.py")
        or fnmatch.fnmatch(path, "src/polyweb/services/cache_*.py")
    )


_CODE_PREFIX_SUITES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("polyweb-ui/", UI_SUITES),
    ("polyweb-landing/", ("ui-quality",)),
    ("polyweb-provider-mock/", ("provider-mock", "code-quality-crap")),
    ("scripts/ci/", ("api-unit",)),
)
_IGNORED_EXACT: frozenset[str] = frozenset({"scripts/ci/agent_context_budget.json"})
_ANY_PREFIX_SUITES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("src/polyweb/", BACKEND_SUITES),
    ("alembic/", BACKEND_SUITES),
    ("tests/unit/", ("api-unit",)),
    ("tests/bdd/", ("api-bdd",)),
    ("formal/", ("formal-tla",)),
)


def _suites_for_path(path: str) -> set[str]:
    if path in _IGNORED_EXACT:
        return set()
    suites: set[str] = set(BACKEND_SUITES) if path in BACKEND_EXACT else set()
    tables = _ANY_PREFIX_SUITES + (() if path.lower().endswith(".md") else _CODE_PREFIX_SUITES)
    for prefix, names in tables:
        if path.startswith(prefix):
            suites.update(names)
    if path.startswith("tests/integration/") and not path.startswith("tests/integration/latency/"):
        suites.add("api-integration")
    if _is_latency_path(path):
        suites.add("api-latency")
    if path == FORMAL_MANIFEST_REL.as_posix():
        suites.add("api-unit")
    if path in _load_formal_watched_paths():
        suites.add("formal-tla")
    return suites


def required_suites_for_files(paths: Sequence[str]) -> list[str]:
    """Return sorted required Woodpecker suite basenames for changed repo paths."""
    suites: set[str] = set()
    for raw in paths:
        if path := re.sub(r"^(?:\./)+", "", raw.strip().replace("\\", "/")).lstrip("/"):
            suites.update(_suites_for_path(path))
    return sorted(suites - MANUAL_ONLY_SUITES)


def crap_scopes_for_files(paths: Sequence[str]) -> list[str]:
    """Return canonical CRAP_SCOPE tokens (`backend`, `ui`, `provider-mock`) for changed paths."""
    scopes: set[str] = set()
    for raw in paths:
        path = re.sub(r"^(?:\./)+", "", raw.strip().replace("\\", "/")).lstrip("/")
        if not path or path in _IGNORED_EXACT:
            continue
        if path in BACKEND_EXACT or (
            path.startswith(("src/polyweb/", "alembic/", "tests/unit/", "tests/integration/"))
            and not path.startswith("tests/integration/latency/")
        ):
            scopes.add("backend")
        if not path.lower().endswith(".md"):
            if path.startswith("polyweb-ui/"):
                scopes.add("ui")
            if path.startswith("polyweb-provider-mock/"):
                scopes.add("provider-mock")
    return [scope for scope in ("backend", "ui", "provider-mock") if scope in scopes]


def _truncate(text: str, limit: int = MAX_DESCRIPTION_LEN) -> str:
    return text if len(text) <= limit else text[: limit - 3].rstrip(" ,;:") + "..."


def _match_suite_group(suite: str, context: str) -> tuple[str, bool] | None:
    """Return `(event, is_sharded)` if `context` matches a Woodpecker status for `suite`."""
    for event in WOODPECKER_EVENTS:
        base = f"ci/woodpecker/{event}/{suite}"
        if context == base:
            return (event, False)
        if context.startswith(f"{base}/") and _SHARD_NUM_RE.fullmatch(context[len(base) + 1 :]):
            return (event, True)
    return None


def _suite_state(suite: str, statuses: Sequence[dict[str, object]]) -> str | None:
    groups: dict[tuple[str, bool], dict[str, tuple[str, str]]] = {}
    for item in statuses:
        ctx = str(item.get("context") or "")
        if (group := _match_suite_group(suite, ctx)) is None:
            continue
        entry = (str(item.get("updated_at") or ""), str(item.get("state") or "pending"))
        prev = groups.setdefault(group, {}).get(ctx)
        if prev is None or (entry[0], -_STATE_RANK.get(entry[1], 0)) > (
            prev[0],
            -_STATE_RANK.get(prev[1], 0),
        ):
            groups[group][ctx] = entry
    if not groups:
        return None
    candidates = [
        (
            max(ts for ts, _ in per_ctx.values()),
            min((st for _, st in per_ctx.values()), key=lambda s: _STATE_RANK.get(s, 0)),
        )
        for per_ctx in groups.values()
    ]
    _, state = max(candidates, key=lambda c: (c[0], -_STATE_RANK.get(c[1], 0)))
    return state


def evaluate_gate(
    required_suites: Sequence[str],
    statuses: Sequence[dict[str, object]],
    *,
    labels: Sequence[str] = (),
) -> GateDecision:
    """Evaluate commit statuses against required suites and PR labels."""
    suites = tuple(sorted(set(required_suites) - MANUAL_ONLY_SUITES))
    if OVERRIDE_LABEL in labels:
        return GateDecision("success", _truncate(f"Bypassed via {OVERRIDE_LABEL} label"), suites)
    if not suites:
        return GateDecision("success", "No Woodpecker suites required for these changes", ())
    buckets: dict[str, list[str]] = {"failed": [], "pending": [], "missing": []}
    for suite in suites:
        state = _suite_state(suite, statuses)
        if state != "success":
            key = (
                "failed"
                if state in {"failure", "error"}
                else ("pending" if state == "pending" else "missing")
            )
            buckets[key].append(suite)
    if buckets["failed"]:
        return GateDecision(
            "failure", _truncate(f"Failed suites: {', '.join(buckets['failed'])}"), suites
        )
    if buckets["pending"] or buckets["missing"]:
        parts = [f"{k}: {', '.join(buckets[k])}" for k in ("pending", "missing") if buckets[k]]
        return GateDecision("pending", _truncate("; ".join(parts)), suites)
    return GateDecision(
        "success",
        _truncate(f"All {len(suites)} required suites passed: {', '.join(suites)}"),
        suites,
    )


class GitHubClient:
    """Minimal stdlib GitHub REST client for PR files, statuses, and commit pulls."""

    def __init__(self, token: str, api_url: str = "https://api.github.com") -> None:
        self._token, self._api_url = token, api_url.rstrip("/")

    def _request(
        self, method: str, url: str, payload: dict[str, object] | None = None
    ) -> tuple[object, dict[str, str]]:
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self._token}",
            "User-Agent": "polyweb-required-ci-gate",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if body is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
            hdrs = {str(k).lower(): str(v) for k, v in resp.headers.items()}
        return (json.loads(raw) if raw else None), hdrs

    def _get_paginated(self, path: str, list_key: str | None = None) -> list[dict[str, object]]:
        items: list[dict[str, object]] = []
        url: str | None = f"{self._api_url}{path}{'&' if '?' in path else '?'}per_page=100"
        while url is not None:
            data, headers = self._request("GET", url)
            rows = data.get(list_key) if list_key and isinstance(data, dict) else data
            if isinstance(rows, list):
                items.extend(x for x in rows if isinstance(x, dict))
            match = _NEXT_LINK_RE.search(headers.get("link") or "")
            url = str(match.group(1)) if match else None
        return items

    def list_pr_files(self, repo: str, pr_number: int) -> list[str]:
        rows = self._get_paginated(f"/repos/{repo}/pulls/{pr_number}/files")
        return [
            v
            for r in rows
            for k in ("filename", "previous_filename")
            if isinstance(v := r.get(k), str)
        ]

    def get_pr_labels(self, repo: str, pr_number: int) -> list[str]:
        return _extract_labels(
            self._request("GET", f"{self._api_url}/repos/{repo}/pulls/{pr_number}")[0]
        )

    def get_commit_statuses(self, repo: str, sha: str) -> list[dict[str, object]]:
        return self._get_paginated(f"/repos/{repo}/commits/{sha}/status", list_key="statuses")

    def list_commit_pulls(self, repo: str, sha: str) -> list[dict[str, object]]:
        return self._get_paginated(f"/repos/{repo}/commits/{sha}/pulls")

    def post_commit_status(
        self, repo: str, sha: str, decision: GateDecision, *, target_url: str | None = None
    ) -> None:
        payload: dict[str, object] = {
            "state": decision.state,
            "context": GATE_CONTEXT,
            "description": decision.description,
        }
        if target_url:
            payload["target_url"] = target_url
        self._request("POST", f"{self._api_url}/repos/{repo}/statuses/{sha}", payload)


def _extract_labels(pr_obj: object) -> list[str]:
    raw = pr_obj.get("labels") if isinstance(pr_obj, dict) else None
    if not isinstance(raw, list):
        return []
    return [str(x["name"]) for x in raw if isinstance(x, dict) and isinstance(x.get("name"), str)]


def sync_pr_gate(
    client: GitHubClient,
    repo: str,
    pr_number: int,
    head_sha: str,
    *,
    labels: Sequence[str] | None = None,
    statuses: Sequence[dict[str, object]] | None = None,
) -> GateDecision:
    """Evaluate a PR and post `ci/required-woodpecker-suites` commit status if changed."""
    pr_labels = list(labels) if labels is not None else client.get_pr_labels(repo, pr_number)
    cur = list(statuses) if statuses is not None else client.get_commit_statuses(repo, head_sha)
    suites = required_suites_for_files(client.list_pr_files(repo, pr_number))
    decision = evaluate_gate(suites, cur, labels=pr_labels)
    existing = next(
        ((i.get("state"), i.get("description")) for i in cur if i.get("context") == GATE_CONTEXT),
        None,
    )
    if existing != (decision.state, decision.description):
        env = [
            os.environ.get(k) for k in ("GITHUB_SERVER_URL", "GITHUB_REPOSITORY", "GITHUB_RUN_ID")
        ]
        run_url = f"{env[0]}/{env[1]}/actions/runs/{env[2]}" if all(env) else None
        client.post_commit_status(repo, head_sha, decision, target_url=run_url)
    return decision


def handle_status_event(
    client: GitHubClient,
    repo: str,
    sha: str,
    *,
    status_context: str | None = None,
    base_branch: str = "main",
) -> list[GateDecision]:
    """Handle a GitHub `status` event by re-evaluating matching open PRs."""
    if status_context == GATE_CONTEXT:
        return []
    matching = [
        pr
        for pr in client.list_commit_pulls(repo, sha)
        if pr.get("state") == "open"
        and isinstance(b := pr.get("base"), dict)
        and b.get("ref") == base_branch
        and isinstance(h := pr.get("head"), dict)
        and h.get("sha") == sha
    ]
    statuses = client.get_commit_statuses(repo, sha) if matching else []
    return [
        sync_pr_gate(client, repo, num, sha, labels=_extract_labels(pr), statuses=statuses)
        for pr in matching
        if isinstance(num := pr.get("number"), int)
    ]


def git_changed_files(base: str, head: str, root: Path | None = None) -> list[str]:
    cmd = ["git", "diff", "--name-only", f"{base}...{head}"]
    proc = subprocess.run(cmd, cwd=root or ROOT, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"git diff failed ({proc.returncode})")
    return [line for line in proc.stdout.splitlines() if line.strip()]


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    for f in ("--base", "--head-sha", "--from-status-sha", "--status-context", "--repo"):
        p.add_argument(f)
    p.add_argument("--list", action="store_true")
    p.add_argument("--crap-scope", action="store_true")
    p.add_argument("--head", default="HEAD")
    p.add_argument("--files", nargs="*")
    p.add_argument("--github-pr", type=int)
    p.add_argument("--base-branch", default="main")
    return p.parse_args(argv)


def _run_github(args: argparse.Namespace) -> int:
    if args.from_status_sha and args.status_context == GATE_CONTEXT:
        return 0
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not args.repo or not token:
        sys.stderr.write("--repo and GITHUB_TOKEN are required for GitHub modes\n")
        return 2
    client = GitHubClient(token, api_url=os.environ.get("GITHUB_API_URL", "https://api.github.com"))
    if args.github_pr is not None:
        if not args.head_sha:
            sys.stderr.write("--head-sha is required with --github-pr\n")
            return 2
        d = sync_pr_gate(client, args.repo, args.github_pr, args.head_sha)
        print(f"PR #{args.github_pr} ({args.head_sha[:8]}): {d.state} - {d.description}")
        return 0
    ds = handle_status_event(
        client,
        args.repo,
        args.from_status_sha,
        status_context=args.status_context,
        base_branch=args.base_branch,
    )
    print(f"Status event {args.from_status_sha[:8]}: updated {len(ds)} PR(s)")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        if args.list or args.crap_scope:
            flag = "--crap-scope" if args.crap_scope else "--list"
            if args.files is None and not args.base:
                sys.stderr.write(f"{flag} requires either --files or --base\n")
                return 2
            paths = (
                list(args.files)
                if args.files is not None
                else git_changed_files(args.base, args.head)
            )
            if args.crap_scope:
                scopes = crap_scopes_for_files(paths)
                if scopes:
                    print(",".join(scopes))
                return 0
            suites = required_suites_for_files(paths)
            if suites:
                print("\n".join(suites))
            return 0
        if args.github_pr is not None or args.from_status_sha:
            return _run_github(args)
    except (RuntimeError, urllib.error.URLError) as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 1
    sys.stderr.write("Specify one of --list, --crap-scope, --github-pr, or --from-status-sha\n")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
