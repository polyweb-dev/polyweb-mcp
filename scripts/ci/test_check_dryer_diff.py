"""Unit and git tests for scripts/ci/check_dryer_diff.py."""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_dryer_diff as dryer_diff

SAMPLE_REPORT = """\
Wrote /repo/.metrics/dry.ednDUPLICATE score=1.00
  src/polyweb/adapters/brave.py:856-872
  src/polyweb/adapters/firecrawl.py:1103-1119

DUPLICATE score=0.94
  polyweb-ui/src/features/activity/ui/TraceScopeDetails.tsx:7-16
  polyweb-ui/src/features/activity/ui/TraceSpanInspector.tsx:42-51

DUPLICATE score=0.80
  src/polyweb/services/cache_admin.py:10-25
  src/polyweb/services/cache_service.py:30-45
"""


class CheckDryerDiffTests(unittest.TestCase):
    def _run(self, *argv: str, stdin: str | None = None) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            if stdin is not None:
                old_stdin = sys.stdin
                sys.stdin = io.StringIO(stdin)
                try:
                    rc = dryer_diff.main(list(argv))
                finally:
                    sys.stdin = old_stdin
            else:
                rc = dryer_diff.main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def test_parses_python_and_ts_clusters_and_filters_by_changed_files_and_threshold(self) -> None:
        # Touched UI file >= 0.85 fails with actionable fileA:start-end <-> fileB:start-end (score)
        rc, out, _ = self._run(
            "--changed-files",
            "./polyweb-ui/src/features/activity/ui/TraceScopeDetails.tsx",
            stdin=SAMPLE_REPORT,
        )
        self.assertEqual(rc, 1)
        self.assertIn(
            "polyweb-ui/src/features/activity/ui/TraceScopeDetails.tsx:7-16 <-> "
            "polyweb-ui/src/features/activity/ui/TraceSpanInspector.tsx:42-51 (0.94)",
            out,
        )
        self.assertNotIn("brave.py", out)

        # Unrelated changed file or below-threshold clone passes cleanly
        for changed in ("src/polyweb/models/common.py", "src/polyweb/services/cache_admin.py"):
            with self.subTest(changed=changed):
                rc_ok, out_ok, _ = self._run("--changed-files", changed, stdin=SAMPLE_REPORT)
                self.assertEqual(rc_ok, 0)
                self.assertIn("0 duplicate cluster(s)", out_ok)

    def test_baseline_report_suppresses_preexisting_but_flags_new_clones(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            baseline = tmp_path / "base.txt"
            current = tmp_path / "head.txt"
            json_out = tmp_path / "out.json"
            baseline.write_text(SAMPLE_REPORT, encoding="utf-8")
            current.write_text(
                SAMPLE_REPORT
                + "\nDUPLICATE score=0.91\n"
                + "  src/polyweb/adapters/brave.py:900-920\n"
                + "  src/polyweb/adapters/serper.py:50-70\n",
                encoding="utf-8",
            )
            rc, out, _ = self._run(
                "--report",
                str(current),
                "--baseline-report",
                str(baseline),
                "--changed-files",
                "src/polyweb/adapters/brave.py",
                "--json-out",
                str(json_out),
            )
            self.assertEqual(rc, 1)
            self.assertIn(
                "src/polyweb/adapters/brave.py:900-920 <-> "
                "src/polyweb/adapters/serper.py:50-70 (0.91)",
                out,
            )
            self.assertNotIn("firecrawl.py", out)
            data = json.loads(json_out.read_text(encoding="utf-8"))
            self.assertEqual(data["baseline_suppressed"], 1)
            self.assertEqual(data["flagged_count"], 1)

    def test_git_diff_base_head_and_missing_report_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            for cmd in (
                ("init", "-b", "main"),
                ("config", "user.email", "ci@example.com"),
                ("config", "user.name", "CI"),
            ):
                subprocess.run(["git", *cmd], cwd=repo, check=True, capture_output=True)
            target = repo / "src/polyweb/adapters/brave.py"
            target.parent.mkdir(parents=True)
            target.write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            subprocess.run(
                ["git", "commit", "-m", "base"], cwd=repo, check=True, capture_output=True
            )
            subprocess.run(
                ["git", "checkout", "-b", "feat"], cwd=repo, check=True, capture_output=True
            )
            target.write_text("x = 2\n", encoding="utf-8")
            subprocess.run(
                ["git", "commit", "-am", "edit"], cwd=repo, check=True, capture_output=True
            )

            rc, out, _ = self._run(
                "--root", str(repo), "--base", "main", "--head", "HEAD", stdin=SAMPLE_REPORT
            )
            self.assertEqual(rc, 1)
            self.assertIn("src/polyweb/adapters/brave.py:856-872", out)

        rc_missing, _, err = self._run("--report", "/no/such/dryer.txt", "--changed-files", "a.py")
        self.assertEqual(rc_missing, 2)
        self.assertIn("does not exist", err)


if __name__ == "__main__":
    unittest.main()
