"""Checks for the deterministic Python file-length gate."""

from __future__ import annotations

import contextlib
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path

import check_file_length


class FileLengthTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)

    def write(self, rel_path: str, lines: int, *, trailing_newline: bool = True) -> Path:
        path = self.root / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        text = "\n".join(f"x{index} = {index}" for index in range(lines))
        path.write_text(text + ("\n" if trailing_newline and lines else ""))
        return path

    def run_main(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = check_file_length.main(["--root", str(self.root), *argv])
        return status, out.getvalue(), err.getvalue()

    def test_counts_physical_lines_including_blank_and_unterminated(self) -> None:
        blank = self.root / "blank.py"
        blank.write_text("# comment\n\n\nvalue = 1\n")
        self.assertEqual(check_file_length.count_lines(blank), 4)
        self.assertEqual(
            check_file_length.count_lines(self.write("open.py", 3, trailing_newline=False)), 3
        )
        self.assertEqual(check_file_length.count_lines(self.write("empty.py", 0)), 0)

    def test_file_at_the_limit_passes_and_one_more_line_fails(self) -> None:
        self.write("src/polyweb/at_limit.py", 5)
        self.assertEqual(self.run_main("--max-lines", "5", "src/polyweb")[0], 0)
        self.write("src/polyweb/over.py", 6)
        status, out, _ = self.run_main("--max-lines", "5", "src/polyweb")
        self.assertEqual(status, 1)
        self.assertIn("src/polyweb/over.py: 6 lines (limit 5, 1 over)", out)
        self.assertIn("1 of 2 Python files exceed 5 lines", out)

    def test_default_scope_skips_migrations_tests_and_non_python_files(self) -> None:
        self.write("src/polyweb/persistence/migrations/versions/0001_big.py", 20)
        self.write("src/polyweb/tests/test_big.py", 20)
        self.write("tests/unit/test_big.py", 20)
        self.write("src/polyweb/notes.txt", 20)
        self.write("polyweb-provider-mock/src/polyweb_provider_mock/small.py", 2)
        status, out, _ = self.run_main("--max-lines", "5")
        self.assertEqual(status, 0)
        self.assertIn("0 of 1 Python files exceed 5 lines", out)

    def test_extra_exclude_glob_removes_matching_files(self) -> None:
        self.write("src/polyweb/generated/big.py", 20)
        self.assertEqual(self.run_main("--max-lines", "5", "src/polyweb")[0], 1)
        status, _, _ = self.run_main(
            "--max-lines", "5", "--exclude", "src/polyweb/generated/*", "src/polyweb"
        )
        self.assertEqual(status, 0)

    def test_json_report_sorts_by_line_count_then_path(self) -> None:
        self.write("src/polyweb/b.py", 8)
        self.write("src/polyweb/a.py", 8)
        self.write("src/polyweb/c.py", 12)
        self.write("src/polyweb/ok.py", 3)
        out = self.root / "test_reports/lint/python-file-lengths.json"
        status, _, _ = self.run_main("--max-lines", "5", "--json-out", str(out), "src/polyweb")
        self.assertEqual(status, 1)
        report = json.loads(out.read_text())
        self.assertEqual(report["max_lines"], 5)
        self.assertEqual(report["files_checked"], 4)
        self.assertEqual(report["violation_count"], 3)
        self.assertEqual(
            report["violations"],
            [
                {"path": "src/polyweb/c.py", "lines": 12, "excess": 7},
                {"path": "src/polyweb/a.py", "lines": 8, "excess": 3},
                {"path": "src/polyweb/b.py", "lines": 8, "excess": 3},
            ],
        )

    def test_clean_run_still_writes_an_empty_json_report(self) -> None:
        self.write("src/polyweb/ok.py", 3)
        out = self.root / "report.json"
        self.assertEqual(self.run_main("--json-out", str(out), "src/polyweb")[0], 0)
        self.assertEqual(json.loads(out.read_text())["violations"], [])

    def test_single_file_argument_is_checked(self) -> None:
        self.write("src/polyweb/big.py", 9)
        self.assertEqual(self.run_main("--max-lines", "5", "src/polyweb/big.py")[0], 1)

    def test_missing_path_is_a_usage_error(self) -> None:
        status, _, err = self.run_main("does/not/exist")
        self.assertEqual(status, 2)
        self.assertIn("Path does not exist: does/not/exist", err)

    def test_max_lines_must_be_positive(self) -> None:
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            check_file_length.main(["--max-lines", "0"])


if __name__ == "__main__":
    unittest.main()
