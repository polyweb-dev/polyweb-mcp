#!/usr/bin/env python3
"""Compute post-merge regression and revert rate from merged GitHub PRs."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

Area = Literal["backend", "ui", "ci", "docs", "other"]
AREAS: tuple[Area, ...] = ("backend", "ui", "ci", "docs", "other")
GH_FIELDS = "number,title,mergedAt,labels,body,files"
REVERT_RE = re.compile(r"^revert\b", re.IGNORECASE)
FIX_RE = re.compile(r"^fix(?:\([^)]*\))?!?:", re.IGNORECASE)
SCOPE_RE = re.compile(r"^(?P<kind>[a-z]+)(?:\((?P<scope>[^)]+)\))?!?:", re.IGNORECASE)
REF_RE = re.compile(r"#(\d+)")
SCOPE_GROUPS: tuple[tuple[Area, frozenset[str]], ...] = (
    ("ui", frozenset({"ui", "dashboard", "frontend", "landing"})),
    ("ci", frozenset({"ci", "woodpecker", "workflow", "lint"})),
    ("docs", frozenset({"docs", "doc", "readme"})),
    (
        "backend",
        frozenset({"api", "mcp", "backend", "cache", "auth", "db", "cli", "tests", "test"}),
    ),
)


@dataclass(frozen=True)
class MergedPR:
    number: int
    title: str
    merged_at: datetime
    labels: tuple[str, ...]
    body: str
    files: tuple[str, ...]


def parse_timestamp(value: str) -> datetime:
    cleaned = value.strip()
    parsed = datetime.fromisoformat(f"{cleaned[:-1]}+00:00" if cleaned.endswith("Z") else cleaned)
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _extract_names(raw: object, key: str) -> tuple[str, ...]:
    if not isinstance(raw, list):
        return ()
    return tuple(
        val
        for item in raw
        if isinstance(
            val := item
            if isinstance(item, str)
            else (item.get(key) if isinstance(item, Mapping) else None),
            str,
        )
    )


def parse_prs(payload: object) -> tuple[MergedPR, ...]:
    if not isinstance(payload, list):
        raise ValueError("Expected a JSON array of merged PR objects")
    return tuple(
        MergedPR(
            number=num,
            title=str(item.get("title") or ""),
            merged_at=parse_timestamp(merged),
            labels=_extract_names(item.get("labels"), "name"),
            body=str(item.get("body") or ""),
            files=_extract_names(item.get("files"), "path"),
        )
        for item in payload
        if isinstance(item, Mapping)
        and isinstance(merged := item.get("mergedAt"), str)
        and isinstance(num := item.get("number"), int)
    )


def _area_for_path(path: str) -> Area:
    norm = re.sub(r"^(?:\./)+", "", path.strip().replace("\\", "/"))
    if (
        norm.startswith(("docs/", "polyweb-docs/", ".agents/", ".claude/"))
        or norm.endswith((".md", ".mdx", ".rst"))
        or norm in {"LICENSE", "NOTICE"}
    ):
        return "docs"
    ci_prefixes = (
        ".github/",
        ".woodpecker/",
        "scripts/ci/",
        "scripts/gcp-ci-worker/",
        "scripts/ci-intel/",
    )
    if norm.startswith(ci_prefixes) or norm == "scripts/crap_report.py":
        return "ci"
    if norm.startswith(("polyweb-ui/", "polyweb-landing/")):
        return "ui"
    if norm.startswith(("src/polyweb/", "tests/", "polyweb-provider-mock/", "formal/")) or norm in {
        "pyproject.toml",
        "alembic.ini",
    }:
        return "backend"
    return "other"


def classify_area(pr: MergedPR) -> Area:
    if pr.files:
        counts: Counter[Area] = Counter(_area_for_path(p) for p in pr.files)
        pool = {a: n for a, n in counts.items() if a != "docs"} or dict(counts)
        return max(AREAS, key=lambda a: (pool.get(a, 0), -AREAS.index(a)))
    if (match := SCOPE_RE.match(pr.title.strip())) is None:
        return "other"
    for token in (
        (match.group("scope") or "").strip().lower(),
        match.group("kind").strip().lower(),
    ):
        for area, names in SCOPE_GROUPS:
            if token in names:
                return area
    return "other"


def classify_reason(pr: MergedPR, window_numbers: set[int]) -> str | None:
    lower_labels = {label.lower() for label in pr.labels}
    if REVERT_RE.match(pr.title.strip()) or any("revert" in label for label in lower_labels):
        return "revert"
    if any("regression" in label for label in lower_labels) or "regression" in pr.title.lower():
        return "regression"
    if FIX_RE.match(pr.title.strip()):
        refs = {int(m.group(1)) for m in REF_RE.finditer(f"{pr.title}\n{pr.body}")}
        if any(ref in window_numbers and ref != pr.number for ref in refs):
            return "followup_fix"
    return None


def _rate(flagged: int, merged: int) -> float:
    return round((flagged / merged) * 100.0, 1) if merged else 0.0


def compute_metrics(prs: Iterable[MergedPR], *, days: int, now: datetime) -> dict[str, object]:
    cutoff = now - timedelta(days=days)
    in_window = sorted((p for p in prs if cutoff <= p.merged_at <= now), key=lambda p: -p.number)
    window_numbers = {pr.number for pr in in_window}
    merged_counts: dict[Area, int] = dict.fromkeys(AREAS, 0)
    flagged_counts: dict[Area, int] = dict.fromkeys(AREAS, 0)
    flagged: list[dict[str, object]] = []
    for pr in in_window:
        area = classify_area(pr)
        merged_counts[area] += 1
        if (reason := classify_reason(pr, window_numbers)) is not None:
            flagged_counts[area] += 1
            flagged.append({"number": pr.number, "title": pr.title, "area": area, "reason": reason})
    total = len(in_window)
    by_area = {
        a: {
            "merged": merged_counts[a],
            "flagged": flagged_counts[a],
            "rate_pct": _rate(flagged_counts[a], merged_counts[a]),
        }
        for a in AREAS
    }
    return {
        "window_days": days,
        "window_start": cutoff.date().isoformat(),
        "window_end": now.date().isoformat(),
        "total_merged": total,
        "regression_count": len(flagged),
        "regression_rate_pct": _rate(len(flagged), total),
        "by_area": by_area,
        "flagged_prs": flagged,
    }


def render_markdown(report: Mapping[str, object]) -> str:
    lines = [
        f"### Post-merge regression & revert rate (last {report['window_days']} days, "
        f"{report['window_start']} to {report['window_end']})",
        "",
        "| Area | Merged PRs | Follow-ups / Reverts | Rate |",
        "| :--- | ---: | ---: | ---: |",
    ]
    by_area = report["by_area"]
    if isinstance(by_area, Mapping):
        for area in AREAS:
            row = by_area[area]
            if isinstance(row, Mapping):
                lines.append(
                    f"| {area} | {row['merged']} | {row['flagged']} | {row['rate_pct']:.1f}% |"
                )
    lines.append(
        f"| **Total** | **{report['total_merged']}** | **{report['regression_count']}** "
        f"| **{report['regression_rate_pct']:.1f}%** |"
    )
    flagged = report["flagged_prs"]
    if isinstance(flagged, list) and flagged:
        lines.extend(
            [
                "",
                *(
                    f"- #{i['number']} [{i['area']}] ({i['reason']}): {i['title']}"
                    for i in flagged
                    if isinstance(i, Mapping)
                ),
            ]
        )
    return "\n".join(lines)


def _load_payload(input_path: str | None, *, limit: int, repo: str | None) -> object:
    if input_path == "-":
        return json.loads(str(sys.stdin.read()))
    if input_path is not None:
        target = Path(input_path)
        if not target.is_file():
            raise FileNotFoundError(f"Input file does not exist: {input_path}")
        return json.loads(target.read_text(encoding="utf-8"))
    cmd = ["gh", "pr", "list", "--state", "merged", "--limit", str(limit), "--json", GH_FIELDS]
    if repo:
        cmd.extend(["-R", repo])
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(
            f"gh pr list failed: {proc.stderr.strip() or proc.stdout.strip() or proc.returncode}"
        )
    return json.loads(proc.stdout)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input")
    parser.add_argument("--days", type=int, default=14)
    parser.add_argument("--now")
    parser.add_argument("--limit", type=int, default=200)
    parser.add_argument("--repo")
    parser.add_argument("--json-out", type=Path)
    args = parser.parse_args(argv)
    if args.days < 1:
        parser.error("--days must be >= 1")
    try:
        now = parse_timestamp(args.now) if args.now else datetime.now(UTC)
        prs = parse_prs(_load_payload(args.input, limit=args.limit, repo=args.repo))
    except (FileNotFoundError, OSError, RuntimeError, ValueError) as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2
    report = compute_metrics(prs, days=args.days, now=now)
    print(render_markdown(report))
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
