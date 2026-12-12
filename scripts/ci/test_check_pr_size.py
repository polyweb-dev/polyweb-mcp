"""Unit and git integration tests for scripts/ci/check_pr_size.py."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_pr_size


class ClassifyPathTests(unittest.TestCase):
    def test_development_code_paths_count_as_code(self) -> None:
        code_paths = [
            "src/polyweb/services/execution.py",
            "src/polyweb/persistence/migrations/versions/0011_example.py",
            "polyweb-ui/src/features/usage/UsageView.tsx",
            "polyweb-landing/src/App.tsx",
            "polyweb-provider-mock/src/polyweb_provider_mock/app.py",
            "scripts/ci/check_pr_size.py",
            "Dockerfile",
            "compose.yaml",
            ".woodpecker/api-unit.yaml",
            "pyproject.toml",
        ]
        for path in code_paths:
            with self.subTest(path=path):
                self.assertEqual(check_pr_size.classify_path(path), "code")

    def test_test_and_verification_paths_are_excluded_as_tests(self) -> None:
        test_paths = [
            "tests/unit/services/test_execution.py",
            "tests/bdd/features/search.feature",
            "polyweb-ui/src/features/usage/UsageView.test.tsx",
            "polyweb-ui/src/test/fixtures.ts",
            "polyweb-ui/tests/e2e/smoke.spec.ts",
            "polyweb-provider-mock/tests/test_app.py",
            "scripts/ci/test_check_pr_size.py",
            "formal/tla/ExecutionAuthority.tla",
        ]
        for path in test_paths:
            with self.subTest(path=path):
                self.assertEqual(check_pr_size.classify_path(path), "tests")

    def test_docs_and_agent_skill_paths_are_excluded_as_docs(self) -> None:
        docs_paths = [
            "README.md",
            "LICENSING.md",
            "LICENSE",
            "NOTICE",
            "polyweb-docs/src/components/VersionSelect.astro",
            "polyweb-docs/src/content/docs/index.mdx",
            "docs/architecture.md",
            ".agents/skills/pull-request-message/SKILL.md",
            "scripts/ci/README.md",
        ]
        for path in docs_paths:
            with self.subTest(path=path):
                self.assertEqual(check_pr_size.classify_path(path), "docs")

    def test_lockfiles_snapshots_and_binaries_are_generated(self) -> None:
        generated_paths = [
            "uv.lock",
            "polyweb-ui/pnpm-lock.yaml",
            "polyweb-docs/pnpm-lock.yaml",
            "polyweb-ui/tests/__snapshots__/home.snap",
            "src/polyweb/generated/client.py",
        ]
        for path in generated_paths:
            with self.subTest(path=path):
                self.assertEqual(check_pr_size.classify_path(path), "generated")
        self.assertEqual(
            check_pr_size.classify_path("src/polyweb/assets/logo.png", binary=True),
            "generated",
        )


class NumstatParsingTests(unittest.TestCase):
    def test_handles_renames_and_binaries(self) -> None:
        raw = "\n".join(
            [
                "12\t4\tsrc/polyweb/services/{old.py => new.py}",
                "5\t1\told/README.md => docs/guide.md",
                "-\t-\tpolyweb-ui/src/assets/icon.png",
                "100\t20\ttests/unit/test_new.py",
            ]
        )
        changes = check_pr_size.parse_numstat(raw)
        self.assertEqual(
            [(c.path, c.added, c.deleted, c.category) for c in changes],
            [
                ("src/polyweb/services/new.py", 12, 4, "code"),
                ("docs/guide.md", 5, 1, "docs"),
                ("polyweb-ui/src/assets/icon.png", 0, 0, "generated"),
                ("tests/unit/test_new.py", 100, 20, "tests"),
            ],
        )

    def test_rejects_malformed_numstat_line(self) -> None:
        with self.assertRaises(ValueError):
            check_pr_size.parse_numstat("not-a-valid-line")


class LimitAndReportTests(unittest.TestCase):
    def test_large_tests_docs_and_lockfiles_pass_when_code_within_limit(self) -> None:
        raw = "\n".join(
            [
                "301\t3\tsrc/polyweb/services/cache.py",
                "681\t11\ttests/unit/services/test_cache.py",
                "22\t2\tpolyweb-docs/src/content/docs/concepts/routing.md",
                "900\t100\tuv.lock",
            ]
        )
        report = check_pr_size.build_report(
            "main", "HEAD", check_pr_size.parse_numstat(raw), max_lines=500
        )
        self.assertTrue(report.passed)
        self.assertEqual(report.code_lines, 304)
        self.assertEqual(report.totals["tests"].total, 692)
        self.assertEqual(report.totals["docs"].total, 24)
        self.assertEqual(report.totals["generated"].total, 1000)

    def test_boundary_at_500_passes_and_501_fails(self) -> None:
        at_limit = check_pr_size.build_report(
            "main",
            "HEAD",
            check_pr_size.parse_numstat("400\t100\tsrc/polyweb/a.py"),
            max_lines=500,
        )
        over_limit = check_pr_size.build_report(
            "main",
            "HEAD",
            check_pr_size.parse_numstat("401\t100\tsrc/polyweb/a.py"),
            max_lines=500,
        )
        self.assertTrue(at_limit.passed)
        self.assertFalse(over_limit.passed)
        self.assertIn("501 > 500 (+1 over)", check_pr_size.render_text(over_limit))

    def test_allow_large_override_passes_with_notice(self) -> None:
        report = check_pr_size.build_report(
            "main",
            "HEAD",
            check_pr_size.parse_numstat("600\t50\tsrc/polyweb/a.py"),
            max_lines=500,
            allow_large=True,
        )
        self.assertTrue(report.passed)
        self.assertIn("--allow-large", check_pr_size.render_text(report))
        self.assertIn("--allow-large", check_pr_size.render_markdown(report))

    def test_size_labels_and_test_delta_advisory(self) -> None:
        self.assertEqual(check_pr_size.resolve_size_label(0, 5), "size:XS")
        self.assertEqual(check_pr_size.resolve_size_label(9), "size:XS")
        self.assertEqual(check_pr_size.resolve_size_label(10), "size:S")
        self.assertEqual(check_pr_size.resolve_size_label(99), "size:M")
        self.assertEqual(check_pr_size.resolve_size_label(499), "size:L")
        self.assertEqual(check_pr_size.resolve_size_label(500), "size:XL")
        self.assertEqual(check_pr_size.resolve_size_label(1000), "size:XXL")

        diff = "\n".join(
            [
                "--- a/src/polyweb/a.py",
                "+++ b/src/polyweb/a.py",
                "+def test_ignored_in_src():",
                "--- a/tests/unit/test_a.py",
                "+++ b/tests/unit/test_a.py",
                "+def test_one():",
                "+async def test_two():",
                "-def test_old():",
                "--- a/polyweb-ui/src/App.test.tsx",
                "+++ b/polyweb-ui/src/App.test.tsx",
                "+  it('renders', () => {})",
                "--- a/tests/bdd/features/a.feature",
                "+++ b/tests/bdd/features/a.feature",
                "+  Scenario: works",
            ]
        )
        self.assertEqual(check_pr_size.count_test_cases_from_diff(diff), 3)

        small_report = check_pr_size.build_report(
            "main",
            "HEAD",
            check_pr_size.parse_numstat("10\t0\tsrc/polyweb/a.py\n20\t0\ttests/test_a.py"),
            max_lines=500,
            net_test_cases=2,
        )
        self.assertIsNone(check_pr_size.render_test_delta_comment(small_report))

        bloated = check_pr_size.build_report(
            "main",
            "HEAD",
            check_pr_size.parse_numstat("50\t0\tsrc/polyweb/a.py\n350\t0\ttests/test_a.py"),
            max_lines=500,
            net_test_cases=12,
        )
        comment = check_pr_size.render_test_delta_comment(bloated)
        self.assertIsNotNone(comment)
        assert comment is not None
        self.assertIn(check_pr_size.TEST_DELTA_MARKER, comment)
        self.assertIn("7.0x code", comment)


class GitIntegrationTests(unittest.TestCase):
    def _git(self, cwd: Path, *args: str) -> None:
        subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)

    def test_cli_checks_three_dot_diff_and_writes_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            self._git(repo, "init", "-b", "main")
            self._git(repo, "config", "user.email", "ci@example.com")
            self._git(repo, "config", "user.name", "CI")

            (repo / "src").mkdir()
            (repo / "src/app.py").write_text("x = 1\n", encoding="utf-8")
            self._git(repo, "add", ".")
            self._git(repo, "commit", "-m", "base")

            self._git(repo, "checkout", "-b", "feat")
            (repo / "src/app.py").write_text(
                "".join(f"x_{i} = {i}\n" for i in range(12)), encoding="utf-8"
            )
            (repo / "tests").mkdir()
            (repo / "tests/test_app.py").write_text(
                "".join(f"assert {i} == {i}\n" for i in range(40)), encoding="utf-8"
            )
            (repo / "README.md").write_text(
                "".join(f"doc {i}\n" for i in range(30)), encoding="utf-8"
            )
            self._git(repo, "add", ".")
            self._git(repo, "commit", "-m", "feature")

            json_out = repo / "out/pr-size.json"
            md_out = repo / "out/summary.md"

            # 12 added + 1 deleted = 13 code lines -> passes max 20, fails max 10.
            rc_pass = check_pr_size.main(
                [
                    "--root",
                    str(repo),
                    "--base",
                    "main",
                    "--head",
                    "HEAD",
                    "--max-lines",
                    "20",
                    "--json-out",
                    str(json_out),
                    "--markdown-summary-out",
                    str(md_out),
                ]
            )
            self.assertEqual(rc_pass, 0)
            payload = json.loads(json_out.read_text(encoding="utf-8"))
            self.assertEqual(payload["code_lines"], 13)
            self.assertEqual(payload["categories"]["tests"]["total"], 40)
            self.assertEqual(payload["categories"]["docs"]["total"], 30)
            self.assertIn("### PR Size Check: PASS", md_out.read_text(encoding="utf-8"))

            rc_fail = check_pr_size.main(
                ["--root", str(repo), "--base", "main", "--head", "HEAD", "--max-lines", "10"]
            )
            self.assertEqual(rc_fail, 1)

            rc_override = check_pr_size.main(
                [
                    "--root",
                    str(repo),
                    "--base",
                    "main",
                    "--head",
                    "HEAD",
                    "--max-lines",
                    "10",
                    "--allow-large",
                ]
            )
            self.assertEqual(rc_override, 0)

    def test_whitespace_only_changes_are_ignored_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            self._git(repo, "init", "-b", "main")
            self._git(repo, "config", "user.email", "ci@example.com")
            self._git(repo, "config", "user.name", "CI")
            (repo / "src").mkdir()
            (repo / "src/app.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
            self._git(repo, "add", ".")
            self._git(repo, "commit", "-m", "base")

            self._git(repo, "checkout", "-b", "ws")
            (repo / "src/app.py").write_text("  x = 1\n\n\n  y = 2\n", encoding="utf-8")
            self._git(repo, "add", ".")
            self._git(repo, "commit", "-m", "reformat")

            json_out = repo / "pr-size.json"
            rc = check_pr_size.main(
                [
                    "--root",
                    str(repo),
                    "--base",
                    "main",
                    "--head",
                    "HEAD",
                    "--json-out",
                    str(json_out),
                ]
            )
            self.assertEqual(rc, 0)
            payload = json.loads(json_out.read_text(encoding="utf-8"))
            self.assertEqual(payload["code_lines"], 0)
            self.assertEqual(payload["size_label"], "size:XS")


if __name__ == "__main__":
    unittest.main()
