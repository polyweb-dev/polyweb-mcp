#!/usr/bin/env python3
"""Fail when a production Python module is longer than the line limit.

The check is deterministic: it reads bytes, counts physical lines (blank lines
and comments included), visits files in sorted order, and sorts the report by
line count, then path. It has no dependencies outside the standard library.

Default scope: `src/polyweb` and `polyweb-provider-mock/src`, without Alembic
revisions (`src/polyweb/persistence/migrations/**`) or test trees. Exclude
patterns use `fnmatch` on repository-relative POSIX paths, so `*` also matches
`/`. Exit status: 0 when every file is within the limit, 1 when at least one
file is too long, 2 for a usage error such as a path that does not exist.
See scripts/ci/README.md.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_MAX_LINES = 1000
DEFAULT_PATHS = ("src/polyweb", "polyweb-provider-mock/src")
DEFAULT_EXCLUDES = (
    "src/polyweb/persistence/migrations/**",
    "tests/**",
    "*/tests/**",
)


@dataclass(frozen=True, order=True)
class Violation:
    path: str
    lines: int


@dataclass(frozen=True)
class Report:
    max_lines: int
    paths: tuple[str, ...]
    excludes: tuple[str, ...]
    files_checked: int
    violations: tuple[Violation, ...]

    def to_json(self) -> dict[str, object]:
        return {
            "max_lines": self.max_lines,
            "paths": list(self.paths),
            "excludes": list(self.excludes),
            "files_checked": self.files_checked,
            "violation_count": len(self.violations),
            "violations": [
                {"path": item.path, "lines": item.lines, "excess": item.lines - self.max_lines}
                for item in self.violations
            ],
        }


def count_lines(path: Path) -> int:
    """Count physical lines; a last line without a newline still counts."""
    data = path.read_bytes()
    if not data:
        return 0
    return data.count(b"\n") + (0 if data.endswith(b"\n") else 1)


def relative(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def is_excluded(rel_path: str, excludes: Iterable[str]) -> bool:
    return any(fnmatch.fnmatchcase(rel_path, pattern) for pattern in excludes)


def python_files(paths: Sequence[Path]) -> list[Path]:
    found: set[Path] = set()
    for path in paths:
        if path.is_file():
            found.add(path)
        else:
            found.update(item for item in path.rglob("*.py") if item.is_file())
    return sorted(found)


def check(root: Path, paths: Sequence[str], max_lines: int, excludes: Sequence[str]) -> Report:
    resolved = [(root / path).resolve() for path in paths]
    missing = [path for path, target in zip(paths, resolved, strict=True) if not target.exists()]
    if missing:
        raise ValueError(f"Path does not exist: {', '.join(missing)}")
    checked = 0
    violations: list[Violation] = []
    for file in python_files(resolved):
        rel_path = relative(file, root.resolve())
        if is_excluded(rel_path, excludes):
            continue
        checked += 1
        lines = count_lines(file)
        if lines > max_lines:
            violations.append(Violation(rel_path, lines))
    violations.sort(key=lambda item: (-item.lines, item.path))
    return Report(max_lines, tuple(paths), tuple(excludes), checked, tuple(violations))


def render(report: Report) -> str:
    rows = [
        f"{item.path}: {item.lines} lines (limit {report.max_lines}, "
        f"{item.lines - report.max_lines} over)"
        for item in report.violations
    ]
    summary = (
        f"{len(report.violations)} of {report.files_checked} Python files exceed "
        f"{report.max_lines} lines"
    )
    return "\n".join([*rows, summary])


def write_json(report: Report, out: Path) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report.to_json(), indent=2) + "\n", encoding="utf-8")


def positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive whole number")
    return number


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "paths", nargs="*", help=f"files or folders to check (default: {' '.join(DEFAULT_PATHS)})"
    )
    parser.add_argument("--root", type=Path, default=ROOT, help="repository root for paths")
    parser.add_argument("--max-lines", type=positive_int, default=DEFAULT_MAX_LINES)
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="GLOB",
        help="extra fnmatch pattern on repository-relative paths; may repeat",
    )
    parser.add_argument("--json-out", type=Path, help="write the JSON report to this file")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    paths = args.paths or list(DEFAULT_PATHS)
    excludes = [*DEFAULT_EXCLUDES, *args.exclude]
    try:
        report = check(args.root, paths, args.max_lines, excludes)
    except ValueError as exc:
        print(f"check_file_length: {exc}", file=sys.stderr)
        return 2
    if args.json_out is not None:
        write_json(report, args.json_out)
    print(render(report))
    return 1 if report.violations else 0


if __name__ == "__main__":
    sys.exit(main())
