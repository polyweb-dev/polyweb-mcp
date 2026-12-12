#!/usr/bin/env python3
"""Enforce byte budgets on always-loaded agent context (skill bodies pass through)."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BUDGET_REL = Path("scripts/ci/agent_context_budget.json")
ALWAYS_LOADED_FILES: tuple[str, ...] = ("AGENTS.md", "GEMINI.md", ".claude/CLAUDE.md")
PASSTHROUGH_METRICS: frozenset[str] = frozenset({"skills_count", "skills_total_bytes"})


def _frontmatter_bytes(path: Path) -> int:
    """Measure leading YAML frontmatter bytes (`--- ... ---`) loaded on every turn."""
    lines = path.read_bytes().splitlines(keepends=True)
    if not lines or lines[0].strip() != b"---":
        return 0
    for idx, line in enumerate(lines[1:], start=1):
        if line.strip() == b"---":
            return sum(len(item) for item in lines[: idx + 1])
    return 0


def measure_budget(root: Path) -> dict[str, int]:
    """Measure byte sizes of always-loaded docs, skill headers, and pass-through bodies."""
    metrics: dict[str, int] = {
        rel: (root / rel).stat().st_size if (root / rel).is_file() else 0
        for rel in ALWAYS_LOADED_FILES
    }
    skills_dir = root / ".agents" / "skills"
    skill_files = sorted(skills_dir.glob("*/SKILL.md")) if skills_dir.is_dir() else []
    metrics["skills_frontmatter_bytes"] = sum(_frontmatter_bytes(p) for p in skill_files)
    metrics["always_loaded_bytes"] = sum(metrics.values())
    metrics["skills_count"] = len(skill_files)
    metrics["skills_total_bytes"] = sum(p.stat().st_size for p in skill_files)
    return metrics


def load_budget_from_git(root: Path, base: str, rel_path: Path) -> dict[str, int] | None:
    """Read baseline budget JSON from `base`, returning None if absent on `base`."""
    proc = subprocess.run(
        ["git", "show", f"{base}:{rel_path.as_posix()}"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    return (
        None
        if proc.returncode != 0
        else {str(k): int(v) for k, v in json.loads(proc.stdout).items()}
    )


def find_growth(base_metrics: dict[str, int], head_metrics: dict[str, int]) -> list[str]:
    """Return lines for any gated (non-passthrough) metric that grew over `base`."""
    return [
        f"{k}: {base_metrics[k]} -> {v} (+{v - base_metrics[k]})"
        for k, v in sorted(head_metrics.items())
        if k not in PASSTHROUGH_METRICS and k in base_metrics and v > base_metrics[k]
    ]


def check_sync(recorded: dict[str, int], measured: dict[str, int]) -> list[str]:
    """Return mismatch descriptions between gated recorded JSON keys and measured files."""
    return [
        f"{k}: recorded={recorded.get(k)}, measured={measured.get(k)}"
        for k in sorted(set(recorded) | set(measured))
        if k not in PASSTHROUGH_METRICS and recorded.get(k) != measured.get(k)
    ]


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--budget-file", type=Path, default=DEFAULT_BUDGET_REL)
    parser.add_argument("--base", help="optional base git ref or SHA to check for growth")
    parser.add_argument("--allow-increase", action="store_true")
    parser.add_argument("--update", action="store_true")
    return parser.parse_args(argv)


def _check_base_growth(args: argparse.Namespace, measured: dict[str, int]) -> int:
    base_metrics = load_budget_from_git(args.root, args.base, args.budget_file)
    if base_metrics is None:
        print(f"Base {args.base} has no {args.budget_file} yet; skipping growth check.")
        return 0
    grown = find_growth(base_metrics, measured)
    if not grown:
        return 0
    print("Always-loaded agent context grew compared to base:\n  " + "\n  ".join(grown))
    if args.allow_increase:
        print("Accepted via --allow-increase (agent-context-increase).")
        return 0
    print("Trim added always-loaded text or add `agent-context-increase` label.", file=sys.stderr)
    return 1


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    budget_path = args.root / args.budget_file
    measured = measure_budget(args.root)
    if args.update:
        budget_path.parent.mkdir(parents=True, exist_ok=True)
        budget_path.write_text(json.dumps(measured, indent=2) + "\n", encoding="utf-8")
        print(f"Updated {args.budget_file}: {json.dumps(measured)}")
        return 0
    if not budget_path.is_file():
        print(f"Missing {args.budget_file}. Run --update.", file=sys.stderr)
        return 1
    recorded = {
        str(k): int(v) for k, v in json.loads(budget_path.read_text(encoding="utf-8")).items()
    }
    sync_diffs = check_sync(recorded, measured)
    if sync_diffs:
        print("Agent context budget out of sync:\n  " + "\n  ".join(sync_diffs), file=sys.stderr)
        return 1
    if args.base and _check_base_growth(args, measured) != 0:
        return 1
    print(
        f"Agent context budget OK: always_loaded={measured['always_loaded_bytes']}B "
        f"(frontmatter={measured['skills_frontmatter_bytes']}B), "
        f"passthrough skills={measured['skills_total_bytes']}B ({measured['skills_count']} skills)."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
