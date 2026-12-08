#!/usr/bin/env python3
"""Summarise a mutmut run into test_reports/mutation/ for the api-mutation artifact.

    uv run python scripts/ci/mutmut_report.py [--mutants-dir mutants] [--out test_reports/mutation]

mutmut keeps one <source>.py.meta JSON file per mutated source file in mutants/, mapping
each mutant to the exit code of its test run. This script turns them into:

- summary.json: counts by status, the mutation score and the score over covered mutants,
  and the same per source file;
- summary.md: those numbers as tables, weakest files first;
- survivors.md: the diff of every surviving mutant (up to MAX_SURVIVOR_DIFFS), by file;
- mutmut-baseline.json: mutmut's own state (mutmut_baseline.py), from which the next run
  restarts and retests only what changed.

An incremental run leaves a .meta for every source file, with the kept verdicts of
unchanged functions, so the report always covers the whole tree.

Score: killed and timed-out mutants over every mutant that was tested or had no test
(Stryker's definition). "Covered" leaves out the mutants no test reaches. Mutants mutmut
skipped or never checked count in neither.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

import mutmut_baseline

# mutmut/stats.py status_by_exit_code (mutmut 3.10); anything else is "suspicious".
STATUS_BY_EXIT_CODE: dict[int | None, str] = {
    1: "killed",
    3: "killed",
    0: "survived",
    5: "no tests",
    33: "no tests",
    2: "interrupted",
    None: "not checked",
    34: "skipped",
    36: "timeout",
    37: "caught by type check",
    -24: "timeout",
    24: "timeout",
    152: "timeout",
    255: "timeout",
    -11: "segfault",
    -9: "segfault",
}
DETECTED = ("killed", "timeout", "caught by type check")
UNDETECTED = ("survived", "no tests", "suspicious", "segfault")
MAX_SURVIVOR_DIFFS = 5000


def status(exit_code: int | None) -> str:
    return STATUS_BY_EXIT_CODE.get(exit_code, "suspicious")


def scores(counts: Counter[str]) -> tuple[float | None, float | None]:
    """(score, covered score) in percent; None when nothing counts."""
    detected = sum(counts[name] for name in DETECTED)
    undetected = sum(counts[name] for name in UNDETECTED)
    covered = detected + undetected - counts["no tests"]
    score = 100 * detected / (detected + undetected) if detected + undetected else None
    return score, (100 * detected / covered if covered else None)


def mutated_by_mutmut(source: str) -> bool:
    """Whether mutmut, configured by pyproject.toml in the cwd, still mutates ``source``.

    The same test as mutmut's walk_mutatable_files: an existing file under source_paths
    that should_mutate accepts (do_not_mutate). A .meta of any other file is stale, left
    by a restored baseline, and counts in neither the report nor the next baseline.
    """
    from mutmut.configuration import config

    cfg = config()
    path = Path(source)
    under_source = any(path.is_relative_to(root) for root in cfg.source_paths)
    return under_source and path.is_file() and cfg.should_mutate(path)


def load_results(
    mutants_dir: Path, mutated: Callable[[str], bool]
) -> dict[str, dict[str, int | None]]:
    """Source path (relative to the repo) -> mutant name -> exit code."""
    results: dict[str, dict[str, int | None]] = {}
    for meta in sorted(mutants_dir.rglob("*.py.meta")):
        source = meta.relative_to(mutants_dir).with_suffix("").as_posix()
        if not mutated(source):
            continue
        data = json.loads(meta.read_text(encoding="utf-8"))
        results[source] = dict(data.get("exit_code_by_key", {}))
    return results


def baseline_record(mutants_dir: Path) -> dict[str, Any]:
    """What fetch_mutmut_baseline.py recorded this run started from."""
    path = mutants_dir / mutmut_baseline.SOURCE_RECORD
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        record = None
    if not isinstance(record, dict) or "baseline" not in record:
        return {"baseline": None, "reason": "unknown: no record from fetch_mutmut_baseline.py"}
    return record


def summarise(results: dict[str, dict[str, int | None]]) -> dict[str, Any]:
    total: Counter[str] = Counter()
    files = []
    for source, exit_codes in results.items():
        counts = Counter(status(code) for code in exit_codes.values())
        if not counts:
            continue
        total += counts
        score, covered = scores(counts)
        files.append(
            {
                "file": source,
                "mutants": sum(counts.values()),
                "score": score,
                "covered_score": covered,
                "counts": dict(counts),
            }
        )
    score, covered = scores(total)
    files.sort(key=lambda f: (f["score"] if f["score"] is not None else 101, -f["mutants"]))
    return {
        "tool": "mutmut",
        "mutants": sum(total.values()),
        "score": score,
        "covered_score": covered,
        "counts": dict(total),
        "files": files,
    }


INCREMENTAL_CAVEAT = (
    "Verdicts of unchanged functions come from that baseline. mutmut maps tests to "
    "functions only for new or edited tests, so a new function that only existing tests "
    "reach (an extracted helper) counts as no tests, and a mutant keeps its verdict when "
    "only a function it calls changed. Compare scores with full runs "
    "(API_MUTATION_FULL=true)."
)


def baseline_note(record: dict[str, Any]) -> str:
    line = mutmut_baseline.describe(record) + "."
    return f"{line} {INCREMENTAL_CAVEAT}" if record.get("baseline") else line


def percent(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.1f}%"


def markdown(summary: dict[str, Any]) -> str:
    counts = summary["counts"]
    lines = [
        "# Backend mutation testing (mutmut)",
        "",
        f"Mutation score **{percent(summary['score'])}**; "
        f"over mutants some test reaches, {percent(summary['covered_score'])}.",
        "",
        baseline_note(summary["baseline"]),
        "",
        "| Status | Mutants |",
        "| --- | ---: |",
        *(f"| {name} | {count} |" for name, count in sorted(counts.items(), key=lambda kv: -kv[1])),
        f"| total | {summary['mutants']} |",
        "",
        "## Files, weakest first",
        "",
        "| File | Mutants | Score | Covered score | Survived | No tests |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for entry in summary["files"]:
        file_counts = entry["counts"]
        lines.append(
            f"| `{entry['file']}` | {entry['mutants']} | {percent(entry['score'])} | "
            f"{percent(entry['covered_score'])} | {file_counts.get('survived', 0)} | "
            f"{file_counts.get('no tests', 0)} |"
        )
    return "\n".join(lines) + "\n"


def survivor_diffs(results: dict[str, dict[str, int | None]], limit: int) -> str:
    """Diffs of surviving mutants, from mutmut's own helper (run from the repo root)."""
    try:
        from mutmut.mutation.diff_apply import get_diff_for_mutant
    except ImportError as error:
        return f"# Surviving mutants\n\nmutmut is not importable ({error}); no diffs.\n"
    lines = ["# Surviving mutants", ""]
    shown = 0
    for source, exit_codes in results.items():
        survivors = sorted(name for name, code in exit_codes.items() if status(code) == "survived")
        if not survivors:
            continue
        lines += [f"## `{source}` ({len(survivors)})", ""]
        for name in survivors:
            if shown >= limit:
                lines.append(f"Diffs stop after {limit} mutants; `mutmut show <name>` prints any.")
                return "\n".join(lines) + "\n"
            try:
                diff = get_diff_for_mutant(name, path=source)
            except Exception as error:  # a stale or odd mutant must not lose the report
                diff = f"(no diff: {error})"
            lines += [f"### {name}", "", "```diff", diff, "```", ""]
            shown += 1
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mutants-dir", type=Path, default=Path("mutants"))
    parser.add_argument("--out", type=Path, default=Path("test_reports/mutation"))
    args = parser.parse_args(argv)
    results = load_results(args.mutants_dir, mutated_by_mutmut)
    if not results:
        print(f"No mutmut results in {args.mutants_dir}", file=sys.stderr)
        return 1
    summary = summarise(results)
    summary["baseline"] = baseline_record(args.mutants_dir)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    (args.out / "summary.md").write_text(markdown(summary), encoding="utf-8")
    (args.out / "survivors.md").write_text(
        survivor_diffs(results, MAX_SURVIVOR_DIFFS), encoding="utf-8"
    )
    baseline = mutmut_baseline.pack(args.mutants_dir, mutated_by_mutmut)
    if baseline is None:
        print(f"No {mutmut_baseline.STATS}; the next run starts without a baseline.")
    else:
        (args.out / mutmut_baseline.FILE_NAME).write_text(json.dumps(baseline), encoding="utf-8")
    counts = ", ".join(f"{name} {count}" for name, count in sorted(summary["counts"].items()))
    print(
        f"Mutation score {percent(summary['score'])} "
        f"(covered {percent(summary['covered_score'])}) over {summary['mutants']} mutants: "
        f"{counts}. Reports in {args.out}/."
    )
    print(mutmut_baseline.describe(summary["baseline"]))
    for entry in summary["files"][:15]:
        print(f"  {percent(entry['score']):>6}  {entry['mutants']:5}  {entry['file']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
