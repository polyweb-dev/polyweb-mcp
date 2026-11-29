# /// script
# requires-python = ">=3.12"
# dependencies = ["edn-format>=0.7.5,<0.8"]
# ///
"""Print high CRAP scores and functions without a score from a Crapper snapshot.

CRAP = CC^2 * (1 - coverage)^3 + CC. Crapper writes the snapshot
(`.metrics/crap.edn`); this script lists every function above the threshold,
worst first, then every function without a score. `--json-out` writes the same
list as JSON. `--check` exits 1 when any function is above the threshold.
See scripts/ci/README.md (code-quality-crap).
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import edn_format  # type: ignore[import-not-found,import-untyped,unused-ignore]

DEFAULT_SNAPSHOT = Path(__file__).resolve().parent.parent / ".metrics" / "crap.edn"


@dataclass(frozen=True)
class Entry:
    namespace: str
    name: str
    complexity: int | None
    coverage: float | None
    crap: float | None

    @property
    def label(self) -> str:
        return f"{self.namespace}.{self.name}"

    def to_json(self) -> dict[str, object]:
        return {
            "function": self.label,
            "namespace": self.namespace,
            "name": self.name,
            "complexity": self.complexity,
            "coverage": self.coverage,
            "crap": self.crap,
        }


@dataclass(frozen=True)
class Report:
    snapshot: str
    threshold: float
    total: int
    above: tuple[Entry, ...]
    unscored: tuple[Entry, ...]

    def to_json(self) -> dict[str, object]:
        return {
            "snapshot": self.snapshot,
            "threshold": self.threshold,
            "functions": self.total,
            "above_threshold_count": len(self.above),
            "unscored_count": len(self.unscored),
            "above_threshold": [entry.to_json() for entry in self.above],
            "unscored": [entry.to_json() for entry in self.unscored],
        }


def parse_entry(raw: Any) -> Entry:
    def field(name: str) -> Any:
        return raw.get(edn_format.Keyword(name))

    return Entry(
        namespace=str(field("namespace")),
        name=str(field("name")),
        complexity=field("complexity"),
        coverage=field("coverage"),
        crap=field("crap"),
    )


def load_entries(snapshot: Path) -> list[Entry]:
    data = edn_format.loads(snapshot.read_text(encoding="utf-8"))
    return [parse_entry(raw) for raw in data[edn_format.Keyword("entries")]]


def build_report(snapshot: Path, entries: Sequence[Entry], threshold: float) -> Report:
    above = [entry for entry in entries if entry.crap is not None and entry.crap > threshold]
    unscored = [entry for entry in entries if entry.crap is None]
    above.sort(key=lambda entry: (-(entry.crap or 0.0), entry.label))
    unscored.sort(key=lambda entry: (entry.namespace, entry.name))
    return Report(str(snapshot), threshold, len(entries), tuple(above), tuple(unscored))


def render(report: Report) -> str:
    rows = [f"{'CRAP':>8}  Function"]
    for entry in [*report.above, *report.unscored]:
        score = "nil" if entry.crap is None else f"{entry.crap:.4f}"
        rows.append(f"{score:>8}  {entry.label}")
    rows.append(
        f"{len(report.above)} of {report.total} functions have CRAP above "
        f"{report.threshold:g}; {len(report.unscored)} have no score"
    )
    return "\n".join(rows)


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "snapshot",
        nargs="?",
        type=Path,
        default=DEFAULT_SNAPSHOT,
        help="Crapper EDN snapshot (default: repository .metrics/crap.edn)",
    )
    parser.add_argument(
        "--threshold", type=float, default=30.0, help="Show scores above this value (default: 30)"
    )
    parser.add_argument("--json-out", type=Path, help="Also write the report as JSON here")
    parser.add_argument(
        "--check", action="store_true", help="Exit 1 when any score is above the threshold"
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        entries = load_entries(args.snapshot)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"crap_report: cannot read snapshot {args.snapshot}: {exc}", file=sys.stderr)
        return 2
    report = build_report(args.snapshot, entries, args.threshold)
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(report.to_json(), indent=2) + "\n", encoding="utf-8")
    print(render(report))
    return 1 if args.check and report.above else 0


if __name__ == "__main__":
    sys.exit(main())
