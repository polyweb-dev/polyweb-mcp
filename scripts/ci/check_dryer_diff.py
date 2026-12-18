#!/usr/bin/env python3
"""Fail when a Dryer duplication report has clone clusters touching changed files.

Parses Dryer text output (`DUPLICATE score=<n>` + indented `<path>:<start>-<end>`),
filters clusters `>= --threshold` (default 0.85) touching PR-changed files, and
optionally ignores identical clusters from `--baseline-report`.
Exit status: 0 clean, 1 clones found, 2 usage/git/IO error.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_THRESHOLD = 0.85
HEADER_RE = re.compile(r"DUPLICATE\s+score=([0-9]+(?:\.[0-9]+)?)\s*$")
LOCATION_RE = re.compile(r"^\s+(.+):(\d+)-(\d+)\s*$")
ClusterKey = tuple[tuple[str, int, int], ...]


@dataclass(frozen=True, order=True)
class CloneLocation:
    path: str
    start: int
    end: int

    def format(self) -> str:
        return f"{self.path}:{self.start}-{self.end}"


@dataclass(frozen=True)
class CloneCluster:
    score: float
    locations: tuple[CloneLocation, ...]

    def key(self) -> ClusterKey:
        return tuple(sorted((loc.path, loc.start, loc.end) for loc in self.locations))

    def format(self) -> str:
        return f"{' <-> '.join(loc.format() for loc in self.locations)} ({self.score:.2f})"

    def to_json(self) -> dict[str, object]:
        locs = [{"path": loc.path, "start": loc.start, "end": loc.end} for loc in self.locations]
        return {"score": self.score, "locations": locs}


def normalize_path(raw: str, root: Path | None = None) -> str:
    cleaned = raw.strip().replace("\\", "/")
    if root is not None and cleaned.startswith("/"):
        prefix = root.resolve().as_posix().rstrip("/") + "/"
        if cleaned.startswith(prefix):
            cleaned = cleaned[len(prefix) :]
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def parse_dryer_report(text: str, root: Path | None = None) -> tuple[CloneCluster, ...]:
    clusters: list[CloneCluster] = []
    score: float | None = None
    locs: list[CloneLocation] = []
    for line in text.splitlines():
        if (header := HEADER_RE.search(line)) is not None:
            if score is not None and len(locs) >= 2:
                clusters.append(CloneCluster(score, tuple(locs)))
            score, locs = float(header.group(1)), []
        elif score is not None and (loc := LOCATION_RE.match(line)) is not None:
            path = normalize_path(loc.group(1), root)
            locs.append(CloneLocation(path, int(loc.group(2)), int(loc.group(3))))
    if score is not None and len(locs) >= 2:
        clusters.append(CloneCluster(score, tuple(locs)))
    return tuple(clusters)


def changed_files_from_git(root: Path, base: str, head: str) -> tuple[str, ...]:
    cmd = ["git", "diff", "--name-only", "--diff-filter=ACMRT", f"{base}...{head}"]
    proc = subprocess.run(cmd, cwd=root, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        raise RuntimeError(f"git diff {base}...{head} failed: {detail}")
    return tuple(sorted({normalize_path(p, root) for p in proc.stdout.splitlines() if p.strip()}))


def filter_clusters(
    clusters: Iterable[CloneCluster],
    changed_files: set[str],
    *,
    threshold: float = DEFAULT_THRESHOLD,
    baseline_keys: set[ClusterKey] | None = None,
) -> tuple[tuple[CloneCluster, ...], int]:
    suppressed = 0
    flagged: list[CloneCluster] = []
    for cluster in clusters:
        if cluster.score < threshold or not any(
            loc.path in changed_files for loc in cluster.locations
        ):
            continue
        if baseline_keys is not None and cluster.key() in baseline_keys:
            suppressed += 1
            continue
        flagged.append(cluster)
    flagged.sort(key=lambda item: (-item.score, item.locations))
    return tuple(flagged), suppressed


def _read_text(path: str | None) -> str:
    if path is None or path == "-":
        return str(sys.stdin.read())
    target = Path(path)
    if not target.is_file():
        raise FileNotFoundError(f"Report file does not exist: {path}")
    return target.read_text(encoding="utf-8")


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--report", help="Dryer text report path (reads stdin when omitted or '-')")
    parser.add_argument(
        "--baseline-report", help="Baseline report whose identical clusters are ignored"
    )
    parser.add_argument("--changed-files", action="extend", nargs="+", help="Changed file paths")
    parser.add_argument("--base", help="Git base ref for git diff")
    parser.add_argument("--head", default="HEAD", help="Git head ref (default: HEAD)")
    parser.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD, help="Min score")
    parser.add_argument("--root", type=Path, default=ROOT, help="Repository root")
    parser.add_argument("--json-out", type=Path, help="Optional JSON output path")
    args = parser.parse_args(argv)
    if not (0.0 < args.threshold <= 1.0):
        parser.error("--threshold must be in (0.0, 1.0]")
    if args.changed_files is None and not args.base:
        parser.error("Provide --changed-files or --base")
    return args


def _load_inputs(args: argparse.Namespace) -> tuple[str, set[ClusterKey] | None, set[str]]:
    report_text = _read_text(args.report)
    baseline_keys = (
        {c.key() for c in parse_dryer_report(_read_text(args.baseline_report), args.root)}
        if args.baseline_report
        else None
    )
    if args.changed_files is not None:
        changed = {normalize_path(p, args.root) for p in args.changed_files if p.strip()}
    else:
        changed = set(changed_files_from_git(args.root, args.base, args.head))
    return report_text, baseline_keys, changed


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        report_text, baseline_keys, changed = _load_inputs(args)
    except (FileNotFoundError, OSError, RuntimeError) as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2
    clusters = parse_dryer_report(report_text, args.root)
    flagged, suppressed = filter_clusters(
        clusters, changed, threshold=args.threshold, baseline_keys=baseline_keys
    )
    for cluster in flagged:
        print(cluster.format())
    suffix = f" ({suppressed} pre-existing suppressed)" if suppressed else ""
    print(
        f"{len(flagged)} duplicate cluster(s) >= {args.threshold:.2f} "
        f"touching {len(changed)} changed file(s){suffix}"
    )
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "threshold": args.threshold,
            "changed_files": sorted(changed),
            "total_clusters": len(clusters),
            "baseline_suppressed": suppressed,
            "flagged_count": len(flagged),
            "flagged": [c.to_json() for c in flagged],
        }
        args.json_out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return 1 if flagged else 0


if __name__ == "__main__":
    raise SystemExit(main())
