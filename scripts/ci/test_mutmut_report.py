"""mutmut result summary, from synthetic mutants/*.meta files."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import mutmut_report


def write_meta(mutants: Path, source: str, exit_codes: dict[str, int | None]) -> None:
    meta = mutants / f"{source}.meta"
    meta.parent.mkdir(parents=True, exist_ok=True)
    meta.write_text(json.dumps({"exit_code_by_key": exit_codes, "durations_by_key": {}}))


class MutmutReportTests(unittest.TestCase):
    def test_score_counts_no_tests_and_leaves_out_skipped(self) -> None:
        counts = mutmut_report.Counter(
            {"killed": 6, "timeout": 1, "survived": 2, "no tests": 1, "skipped": 5}
        )
        score, covered = mutmut_report.scores(counts)
        self.assertAlmostEqual(score or 0, 70.0)
        self.assertAlmostEqual(covered or 0, 7 / 9 * 100)

    def test_exit_codes_map_like_mutmut(self) -> None:
        self.assertEqual(mutmut_report.status(1), "killed")
        self.assertEqual(mutmut_report.status(0), "survived")
        self.assertEqual(mutmut_report.status(33), "no tests")
        self.assertEqual(mutmut_report.status(-24), "timeout")
        self.assertEqual(mutmut_report.status(None), "not checked")
        self.assertEqual(mutmut_report.status(99), "suspicious")

    def test_report_files_weakest_first(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            mutants = root / "mutants"
            write_meta(mutants, "src/polyweb/strong.py", {"a__mutmut_1": 1, "a__mutmut_2": 1})
            write_meta(mutants, "src/polyweb/weak.py", {"b__mutmut_1": 0, "b__mutmut_2": 1})
            write_meta(mutants, "src/polyweb/untested.py", {"c__mutmut_1": 33})
            out = root / "report"
            with (
                patch.object(mutmut_report, "survivor_diffs", return_value="# Surviving\n"),
                patch.object(mutmut_report, "mutated_by_mutmut", lambda source: True),
                patch("builtins.print"),
            ):
                self.assertEqual(
                    mutmut_report.main(["--mutants-dir", str(mutants), "--out", str(out)]), 0
                )
            summary = json.loads((out / "summary.json").read_text())
            self.assertEqual(summary["mutants"], 5)
            self.assertAlmostEqual(summary["score"], 60.0)
            self.assertAlmostEqual(summary["covered_score"], 75.0)
            self.assertEqual(
                [entry["file"] for entry in summary["files"]],
                ["src/polyweb/untested.py", "src/polyweb/weak.py", "src/polyweb/strong.py"],
            )
            self.assertIn("| `src/polyweb/weak.py` | 2 | 50.0% |", (out / "summary.md").read_text())
            self.assertTrue((out / "survivors.md").is_file())

    def test_no_results_fails(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch("builtins.print"):
            self.assertEqual(mutmut_report.main(["--mutants-dir", directory]), 1)


if __name__ == "__main__":
    unittest.main()
