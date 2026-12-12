#!/usr/bin/env python3
"""Fail when a PR changes more than the allowed number of development code lines.

Uses `git diff --numstat --find-renames <base>...<head>` and classifies every
changed file into one of four categories:

- `code`      — production, UI, mock, scripts, and config files (counted)
- `tests`     — test suites, colocated `*.test.*`/`*.spec.*`, BDD features, TLA+ models
- `docs`      — `polyweb-docs/`, `docs/`, Markdown/text docs, legal files, agent skills
- `generated` — lockfiles, snapshots, generated directories, and binary files

Only `code` lines (`added + deleted`) count toward `--max-lines` (default: 500).
Exit status: 0 when within the limit (or `--allow-large` is set), 1 when over
the limit, 2 for a usage or git error. See scripts/ci/README.md.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import re
import subprocess
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_MAX_LINES = 500
DEFAULT_WARN_TEST_LINES = 300
DEFAULT_WARN_TEST_CASES = 10
TEST_DELTA_MARKER = "<!-- polyweb-test-delta -->"

SIZE_THRESHOLDS: tuple[tuple[int, str], ...] = (
    (10, "size:XS"),
    (30, "size:S"),
    (100, "size:M"),
    (500, "size:L"),
    (1000, "size:XL"),
)

TEST_CASE_RE = re.compile(
    r"^\s*(?:(?:async\s+)?def\s+test_|(?:it|test)(?:\.\w+)*\s*[(<]|Scenario(?:\s+Outline)?\s*:)"
)

Category = Literal["code", "tests", "docs", "generated"]
CATEGORIES: tuple[Category, ...] = ("code", "tests", "docs", "generated")

GENERATED_PATTERNS: tuple[str, ...] = (
    "uv.lock",
    "*/uv.lock",
    "pnpm-lock.yaml",
    "*/pnpm-lock.yaml",
    "package-lock.json",
    "*/package-lock.json",
    "yarn.lock",
    "*/yarn.lock",
    "*.snap",
    "*.snapshot",
    "generated/*",
    "*/generated/*",
)

TEST_PATTERNS: tuple[str, ...] = (
    "tests/*",
    "*/tests/*",
    "polyweb-ui/src/test/*",
    "formal/*",
    "*.feature",
    "*.test.*",
    "*.spec.*",
    "test_*.py",
    "*/test_*.py",
    "*_test.py",
    "*/conftest.py",
    "conftest.py",
)

DOCS_PATTERNS: tuple[str, ...] = (
    "polyweb-docs/*",
    "docs/*",
    ".agents/*",
    ".claude/*",
    ".codex/*",
    ".cursor/*",
    ".gemini/*",
    "*.md",
    "*.mdx",
    "*.rst",
    "*.txt",
    "LICENSE",
    "*/LICENSE",
    "NOTICE",
    "*/NOTICE",
)

RENAME_BRACE_RE = re.compile(r"\{[^{}]* => ([^{}]*)\}")


@dataclass(frozen=True)
class FileChange:
    path: str
    added: int
    deleted: int
    category: Category
    binary: bool = False

    @property
    def total(self) -> int:
        return self.added + self.deleted


@dataclass(frozen=True)
class CategoryTotals:
    category: Category
    files: int
    added: int
    deleted: int

    @property
    def total(self) -> int:
        return self.added + self.deleted


@dataclass(frozen=True)
class TestDelta:
    net_lines: int
    total_lines: int
    net_cases: int
    warn_lines: int = DEFAULT_WARN_TEST_LINES
    warn_cases: int = DEFAULT_WARN_TEST_CASES

    @property
    def advisory_triggered(self) -> bool:
        return self.net_lines >= self.warn_lines or self.net_cases >= self.warn_cases


def resolve_size_label(code_lines: int, fallback_lines: int = 0) -> str:
    """Map effective changed lines to a `size:XS..XXL` label."""
    effective = code_lines if code_lines > 0 else fallback_lines
    for upper_bound, label in SIZE_THRESHOLDS:
        if effective < upper_bound:
            return label
    return "size:XXL"


@dataclass(frozen=True)
class Report:
    base: str
    head: str
    max_lines: int
    allow_large: bool
    files: tuple[FileChange, ...]
    totals: dict[Category, CategoryTotals]
    test_delta: TestDelta = TestDelta(net_lines=0, total_lines=0, net_cases=0)

    @property
    def code_lines(self) -> int:
        return self.totals["code"].total

    @property
    def size_label(self) -> str:
        fallback = self.totals["tests"].total + self.totals["docs"].total
        return resolve_size_label(self.code_lines, fallback)

    @property
    def exceeded(self) -> bool:
        return self.code_lines > self.max_lines

    @property
    def passed(self) -> bool:
        return not self.exceeded or self.allow_large

    def code_files(self) -> list[FileChange]:
        items = [item for item in self.files if item.category == "code"]
        return sorted(items, key=lambda item: (-item.total, item.path))

    def to_json(self) -> dict[str, object]:
        return {
            "base": self.base,
            "head": self.head,
            "max_lines": self.max_lines,
            "allow_large": self.allow_large,
            "code_lines": self.code_lines,
            "size_label": self.size_label,
            "excess": max(0, self.code_lines - self.max_lines),
            "passed": self.passed,
            "test_delta": {
                "net_lines": self.test_delta.net_lines,
                "total_lines": self.test_delta.total_lines,
                "net_cases": self.test_delta.net_cases,
                "advisory_triggered": self.test_delta.advisory_triggered,
            },
            "categories": {
                cat: {
                    "files": self.totals[cat].files,
                    "added": self.totals[cat].added,
                    "deleted": self.totals[cat].deleted,
                    "total": self.totals[cat].total,
                }
                for cat in CATEGORIES
            },
            "code_files": [
                {
                    "path": item.path,
                    "added": item.added,
                    "deleted": item.deleted,
                    "total": item.total,
                }
                for item in self.code_files()
            ],
        }


def normalize_numstat_path(raw_path: str) -> str:
    """Resolve `git diff --numstat --find-renames` paths to the destination POSIX path."""
    path = raw_path.strip()
    if " => " in path:
        if "{" in path and "}" in path:
            path = RENAME_BRACE_RE.sub(r"\1", path)
            path = re.sub(r"/{2,}", "/", path).lstrip("/")
        else:
            path = path.split(" => ", 1)[1]
    return path.replace("\\", "/")


def _matches_any(rel_path: str, patterns: Iterable[str]) -> bool:
    return any(fnmatch.fnmatchcase(rel_path, pattern) for pattern in patterns)


def classify_path(rel_path: str, *, binary: bool = False) -> Category:
    """Classify a repo-relative POSIX path into code, tests, docs, or generated."""
    if binary or _matches_any(rel_path, GENERATED_PATTERNS):
        return "generated"
    if _matches_any(rel_path, TEST_PATTERNS):
        return "tests"
    if _matches_any(rel_path, DOCS_PATTERNS):
        return "docs"
    return "code"


def parse_numstat(output: str) -> list[FileChange]:
    """Parse `git diff --numstat` lines into classified FileChange records."""
    changes: list[FileChange] = []
    for raw_line in output.splitlines():
        if not raw_line.strip():
            continue
        parts = raw_line.split("\t", 2)
        if len(parts) != 3:
            raise ValueError(f"Malformed git numstat line: {raw_line!r}")
        added_raw, deleted_raw, path_raw = parts
        path = normalize_numstat_path(path_raw)
        if added_raw == "-" or deleted_raw == "-":
            changes.append(
                FileChange(path=path, added=0, deleted=0, category="generated", binary=True)
            )
            continue
        added = int(added_raw)
        deleted = int(deleted_raw)
        category = classify_path(path)
        changes.append(FileChange(path=path, added=added, deleted=deleted, category=category))
    return changes


def count_test_cases_from_diff(diff_text: str) -> int:
    """Count net added test declarations across test files in a zero-context git diff."""
    in_test_file = False
    net_cases = 0
    for line in diff_text.splitlines():
        if line.startswith("+++ "):
            target = line[4:].removeprefix("b/")
            if target != "/dev/null":
                in_test_file = classify_path(target) == "tests"
            continue
        if line.startswith("--- "):
            source = line[4:].removeprefix("a/")
            in_test_file = source != "/dev/null" and classify_path(source) == "tests"
            continue
        if not in_test_file or not line or line[:3] in ("+++", "---"):
            continue
        sign = 1 if line[0] == "+" else (-1 if line[0] == "-" else 0)
        if sign != 0 and TEST_CASE_RE.match(line[1:]):
            net_cases += sign
    return net_cases


def build_report(
    base: str,
    head: str,
    changes: Sequence[FileChange],
    *,
    max_lines: int,
    allow_large: bool = False,
    net_test_cases: int = 0,
    warn_test_lines: int = DEFAULT_WARN_TEST_LINES,
    warn_test_cases: int = DEFAULT_WARN_TEST_CASES,
) -> Report:
    """Aggregate classified file changes into a deterministic Report."""
    ordered = tuple(sorted(changes, key=lambda item: item.path))
    totals: dict[Category, CategoryTotals] = {}
    for cat in CATEGORIES:
        bucket = [item for item in ordered if item.category == cat]
        totals[cat] = CategoryTotals(
            category=cat,
            files=len(bucket),
            added=sum(item.added for item in bucket),
            deleted=sum(item.deleted for item in bucket),
        )
    tests = totals["tests"]
    test_delta = TestDelta(
        net_lines=tests.added - tests.deleted,
        total_lines=tests.total,
        net_cases=net_test_cases,
        warn_lines=warn_test_lines,
        warn_cases=warn_test_cases,
    )
    return Report(
        base=base,
        head=head,
        max_lines=max_lines,
        allow_large=allow_large,
        files=ordered,
        totals=totals,
        test_delta=test_delta,
    )


def ensure_base_ref(root: Path, base: str, head: str) -> None:
    """Fetch `base` from origin (unshallowing if needed) so `base...head` works in shallow CI."""
    branch = base.removeprefix("origin/")
    subprocess.run(
        ["git", "fetch", "--no-tags", "--depth=200", "origin", branch],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    probe = subprocess.run(
        ["git", "merge-base", base, head],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode != 0:
        subprocess.run(
            ["git", "fetch", "--unshallow", "--no-tags", "origin"],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
        subprocess.run(
            ["git", "fetch", "--no-tags", "origin", branch],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )


def git_numstat(root: Path, base: str, head: str, *, ignore_whitespace: bool = True) -> str:
    """Run `git diff --numstat --find-renames <base>...<head>` in `root`."""
    cmd = ["git", "-c", "core.quotepath=false", "diff", "--numstat", "--find-renames"]
    if ignore_whitespace:
        cmd.extend(["--ignore-all-space", "--ignore-blank-lines"])
    cmd.append(f"{base}...{head}")
    proc = subprocess.run(cmd, cwd=root, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        detail = proc.stderr.strip() or f"exit status {proc.returncode}"
        raise RuntimeError(f"git diff failed for {base}...{head}: {detail}")
    return proc.stdout


def git_test_diff(root: Path, base: str, head: str) -> str:
    """Run a zero-context diff for test case counting."""
    cmd = ["git", "-c", "core.quotepath=false", "diff", "-U0", "--find-renames", f"{base}...{head}"]
    proc = subprocess.run(cmd, cwd=root, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        detail = proc.stderr.strip() or f"exit status {proc.returncode}"
        raise RuntimeError(f"git diff -U0 failed for {base}...{head}: {detail}")
    return proc.stdout


def _status_label(report: Report) -> str:
    if not report.exceeded:
        return "PASS"
    return "PASS (override: --allow-large)" if report.allow_large else "FAIL"


def render_text(report: Report) -> str:
    """Render a readable terminal summary."""
    status = _status_label(report)
    lines = [
        f"PR size check ({report.base}...{report.head}): {status} [{report.size_label}] "
        f"({report.code_lines} / {report.max_lines} code lines changed)",
        "",
        f"{'Category':<10} {'Files':>6} {'Added':>8} {'Deleted':>8} {'Total':>8}  Counted",
    ]
    for cat in CATEGORIES:
        t = report.totals[cat]
        counted = f"yes (limit {report.max_lines})" if cat == "code" else "no"
        lines.append(
            f"{cat.capitalize():<10} {t.files:>6} {f'+{t.added}':>8} "
            f"{f'-{t.deleted}':>8} {t.total:>8}  {counted}"
        )
    all_files = sum(report.totals[c].files for c in CATEGORIES)
    all_added = sum(report.totals[c].added for c in CATEGORIES)
    all_deleted = sum(report.totals[c].deleted for c in CATEGORIES)
    lines.append(
        f"{'Total':<10} {all_files:>6} {f'+{all_added}':>8} "
        f"{f'-{all_deleted}':>8} {all_added + all_deleted:>8}"
    )

    code_files = report.code_files()
    if code_files:
        lines.append("")
        lines.append("Changed code files:")
        for item in code_files:
            lines.append(f"  +{item.added:<5} -{item.deleted:<5} ({item.total})  {item.path}")

    td = report.test_delta
    if td.advisory_triggered:
        lines.append("")
        lines.append(
            f"Advisory (test growth): net {td.net_lines:+d} test lines, "
            f"{td.net_cases:+d} test cases. Check that new tests guard realistic regressions "
            "and fold redundant parametrize/table cases before merging."
        )

    if report.exceeded and not report.allow_large:
        over = report.code_lines - report.max_lines
        lines.append("")
        lines.append(
            f"Code diff exceeds limit: {report.code_lines} > {report.max_lines} (+{over} over). "
            "Split the PR into smaller stacked PRs, or pass --allow-large (PR_SIZE_ALLOW_LARGE=1) "
            "if an exception is justified."
        )
    return "\n".join(lines)


def render_test_delta_comment(report: Report) -> str | None:
    """Render an advisory PR comment when test growth exceeds thresholds, else None."""
    td = report.test_delta
    if not td.advisory_triggered:
        return None
    ratio = f" ({td.total_lines / report.code_lines:.1f}x code)" if report.code_lines > 0 else ""
    return (
        f"{TEST_DELTA_MARKER}\n"
        f"**Test suite growth advisory** (`{report.size_label}`): "
        f"net **{td.net_lines:+d} test lines**{ratio} and **{td.net_cases:+d} test cases**.\n\n"
        "Before merging, double-check that new tests guard realistic regressions that types and "
        "existing suites miss—fold duplicate branches into existing tables and drop temporary "
        "proof tests that do not earn permanent CI/mutation cost.\n"
    )


def render_markdown(report: Report) -> str:
    """Render a compact Markdown summary suitable for GITHUB_STEP_SUMMARY."""
    status = _status_label(report)
    lines = [
        f"### PR Size Check: {status} (`{report.size_label}`)",
        "",
        f"Development code changed: **{report.code_lines} / {report.max_lines} lines**",
        "",
        "| Category | Files | Added | Deleted | Total | Counted |",
        "| :--- | ---: | ---: | ---: | ---: | :--- |",
    ]
    for cat in CATEGORIES:
        t = report.totals[cat]
        counted = f"yes (limit {report.max_lines})" if cat == "code" else "no"
        lines.append(
            f"| {cat.capitalize()} | {t.files} | +{t.added} | -{t.deleted} "
            f"| {t.total} | {counted} |"
        )
    td = report.test_delta
    if td.advisory_triggered:
        lines.extend(
            [
                "",
                f"> **Test growth advisory:** net **{td.net_lines:+d} test lines**, "
                f"**{td.net_cases:+d} test cases** (thresholds: {td.warn_lines} lines / "
                f"{td.warn_cases} cases).",
            ]
        )
    code_files = report.code_files()[:20]
    if code_files:
        lines.extend(["", "<details><summary>Changed code files (top 20)</summary>", ""])
        lines.append("| File | Added | Deleted | Total |")
        lines.append("| :--- | ---: | ---: | ---: |")
        for item in code_files:
            lines.append(f"| `{item.path}` | +{item.added} | -{item.deleted} | {item.total} |")
        lines.extend(["", "</details>"])
    return "\n".join(lines) + "\n"


def positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive whole number")
    return number


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--root", type=Path, default=ROOT, help="repository root")
    parser.add_argument("--base", default="origin/main", help="base git ref or SHA")
    parser.add_argument("--head", default="HEAD", help="head git ref or SHA")
    parser.add_argument(
        "--max-lines",
        type=positive_int,
        default=DEFAULT_MAX_LINES,
        help=f"maximum allowed changed development code lines (default: {DEFAULT_MAX_LINES})",
    )
    parser.add_argument(
        "--allow-large",
        action="store_true",
        help="allow exceeding the limit (for example PR_SIZE_ALLOW_LARGE=1 in Woodpecker)",
    )
    parser.add_argument(
        "--fetch-base",
        action="store_true",
        help="fetch the base branch from origin before diffing (for shallow CI clones)",
    )
    parser.add_argument(
        "--include-whitespace",
        action="store_true",
        help="include whitespace-only and blank-line changes in numstat counts",
    )
    parser.add_argument(
        "--warn-test-lines",
        type=positive_int,
        default=DEFAULT_WARN_TEST_LINES,
        help=f"advisory threshold for net added test lines (default: {DEFAULT_WARN_TEST_LINES})",
    )
    parser.add_argument(
        "--warn-test-cases",
        type=positive_int,
        default=DEFAULT_WARN_TEST_CASES,
        help=f"advisory threshold for net added test cases (default: {DEFAULT_WARN_TEST_CASES})",
    )
    parser.add_argument("--json-out", type=Path, help="write JSON report to this path")
    parser.add_argument(
        "--markdown-summary-out",
        type=Path,
        help="append Markdown summary to this path (for example $GITHUB_STEP_SUMMARY)",
    )
    parser.add_argument(
        "--comment-markdown-out",
        type=Path,
        help="write advisory test-growth PR comment Markdown (empty file when below thresholds)",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        if args.fetch_base:
            ensure_base_ref(args.root, args.base, args.head)
        raw_numstat = git_numstat(
            args.root, args.base, args.head, ignore_whitespace=not args.include_whitespace
        )
        changes = parse_numstat(raw_numstat)
        has_tests = any(item.category == "tests" for item in changes)
        net_cases = (
            count_test_cases_from_diff(git_test_diff(args.root, args.base, args.head))
            if has_tests
            else 0
        )
    except (RuntimeError, ValueError) as exc:
        print(f"check_pr_size: {exc}", file=sys.stderr)
        return 2
    report = build_report(
        args.base,
        args.head,
        changes,
        max_lines=args.max_lines,
        allow_large=args.allow_large,
        net_test_cases=net_cases,
        warn_test_lines=args.warn_test_lines,
        warn_test_cases=args.warn_test_cases,
    )
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(report.to_json(), indent=2) + "\n", encoding="utf-8")
    if args.markdown_summary_out is not None:
        args.markdown_summary_out.parent.mkdir(parents=True, exist_ok=True)
        with args.markdown_summary_out.open("a", encoding="utf-8") as fh:
            fh.write(render_markdown(report))
    if args.comment_markdown_out is not None:
        args.comment_markdown_out.parent.mkdir(parents=True, exist_ok=True)
        body = render_test_delta_comment(report) or ""
        args.comment_markdown_out.write_text(body, encoding="utf-8")
    print(render_text(report))
    return 0 if report.passed else 1


if __name__ == "__main__":
    sys.exit(main())
