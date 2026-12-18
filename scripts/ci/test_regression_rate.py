"""Unit tests for scripts/ci/regression_rate.py."""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import regression_rate

SAMPLE_PRS = [
    {
        "number": 297,
        "title": "fix(ui): stamp dialog-content slot on CommandPalette",
        "mergedAt": "2026-12-17T12:00:00Z",
        "labels": [{"name": "regression"}, {"name": "size:S"}],
        "body": "Fixes #256 modal backdrop bug.",
        "files": [{"path": "polyweb-ui/src/app/layout/CommandPalette.tsx"}],
    },
    {
        "number": 295,
        "title": "feat(cache): add Qdrant fingerprint isolation",
        "mergedAt": "2026-12-15T10:00:00Z",
        "labels": [{"name": "size:M"}],
        "body": "Initial feature.",
        "files": [{"path": "src/polyweb/services/cache_semantic.py"}, {"path": "README.md"}],
    },
    {
        "number": 296,
        "title": "fix(cache): handle empty fingerprint from #295",
        "mergedAt": "2026-12-16T09:00:00Z",
        "labels": [],
        "body": "Follow-up fix for #295.",
        "files": [{"path": "src/polyweb/services/cache_semantic.py"}],
    },
    {
        "number": 294,
        "title": 'Revert "chore(ci): drop lint check"',
        "mergedAt": "2026-12-12T08:00:00Z",
        "labels": [],
        "body": "",
        "files": [{"path": ".github/workflows/pr-checks.yml"}],
    },
    {
        "number": 293,
        "title": "docs(readme): clarify setup",
        "mergedAt": "2026-12-10T08:00:00Z",
        "labels": [],
        "body": "",
        "files": [{"path": "docs/setup.md"}],
    },
    {
        "number": 292,
        "title": "fix(api): unrelated bug from old PR #100",
        "mergedAt": "2026-12-11T08:00:00Z",
        "labels": [],
        "body": "Fixes #100 (outside window, not a regression).",
        "files": [],
    },
    {
        "number": 200,
        "title": "fix(ui): outside window PR",
        "mergedAt": "2026-11-01T08:00:00Z",
        "labels": [{"name": "regression"}],
        "body": "",
        "files": [{"path": "polyweb-ui/src/App.tsx"}],
    },
]


class RegressionRateTests(unittest.TestCase):
    def _run(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = regression_rate.main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def test_computes_window_rates_area_breakdown_and_json_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            inp = tmp_path / "prs.json"
            out_json = tmp_path / "metrics.json"
            inp.write_text(json.dumps(SAMPLE_PRS), encoding="utf-8")

            rc, stdout, _ = self._run(
                "--input",
                str(inp),
                "--days",
                "14",
                "--now",
                "2026-12-18T00:00:00Z",
                "--json-out",
                str(out_json),
            )
            self.assertEqual(rc, 0)
            self.assertIn("| Area | Merged PRs | Follow-ups / Reverts | Rate |", stdout)
            self.assertIn("| **Total** | **6** | **3** | **50.0%** |", stdout)
            self.assertIn("#297 [ui] (regression)", stdout)
            self.assertIn("#296 [backend] (followup_fix)", stdout)
            self.assertIn("#294 [ci] (revert)", stdout)
            self.assertNotIn("#292", stdout)
            self.assertNotIn("#200", stdout)

            metrics = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(metrics["total_merged"], 6)
            self.assertEqual(metrics["regression_count"], 3)
            self.assertEqual(metrics["regression_rate_pct"], 50.0)
            self.assertEqual(
                metrics["by_area"]["backend"], {"merged": 3, "flagged": 1, "rate_pct": 33.3}
            )
            self.assertEqual(
                metrics["by_area"]["ui"], {"merged": 1, "flagged": 1, "rate_pct": 100.0}
            )
            self.assertEqual(
                metrics["by_area"]["ci"], {"merged": 1, "flagged": 1, "rate_pct": 100.0}
            )
            self.assertEqual(
                metrics["by_area"]["docs"], {"merged": 1, "flagged": 0, "rate_pct": 0.0}
            )

    def test_empty_window_and_missing_input_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            empty = Path(tmp) / "empty.json"
            empty.write_text("[]", encoding="utf-8")
            rc, stdout, _ = self._run("--input", str(empty), "--now", "2026-12-18T00:00:00Z")
            self.assertEqual(rc, 0)
            self.assertIn("| **Total** | **0** | **0** | **0.0%** |", stdout)

        rc_err, _, stderr = self._run("--input", "/no/such/prs.json")
        self.assertEqual(rc_err, 2)
        self.assertIn("does not exist", stderr)


if __name__ == "__main__":
    unittest.main()
