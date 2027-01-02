"""Unit tests for scripts/ci/check_required_ci.py."""

from __future__ import annotations

import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_required_ci as gate


class _FakeGitHubClient(gate.GitHubClient):
    def __init__(
        self,
        *,
        files_by_pr: dict[int, list[str]] | None = None,
        labels_by_pr: dict[int, list[str]] | None = None,
        statuses_by_sha: dict[str, list[dict[str, object]]] | None = None,
        pulls_by_sha: dict[str, list[dict[str, object]]] | None = None,
    ) -> None:
        super().__init__("fake-token")
        self.files_by_pr = files_by_pr or {}
        self.labels_by_pr = labels_by_pr or {}
        self.statuses_by_sha = statuses_by_sha or {}
        self.pulls_by_sha = pulls_by_sha or {}
        self.posted: list[tuple[str, str, gate.GateDecision]] = []
        self.calls: list[str] = []

    def list_pr_files(self, repo: str, pr_number: int) -> list[str]:
        self.calls.append(f"files:{pr_number}")
        return list(self.files_by_pr.get(pr_number, []))

    def get_pr_labels(self, repo: str, pr_number: int) -> list[str]:
        self.calls.append(f"labels:{pr_number}")
        return list(self.labels_by_pr.get(pr_number, []))

    def get_commit_statuses(self, repo: str, sha: str) -> list[dict[str, object]]:
        self.calls.append(f"statuses:{sha}")
        return list(self.statuses_by_sha.get(sha, []))

    def list_commit_pulls(self, repo: str, sha: str) -> list[dict[str, object]]:
        self.calls.append(f"pulls:{sha}")
        return list(self.pulls_by_sha.get(sha, []))

    def post_commit_status(
        self, repo: str, sha: str, decision: gate.GateDecision, *, target_url: str | None = None
    ) -> None:
        self.calls.append(f"post:{sha}")
        self.posted.append((repo, sha, decision))


BACKEND = ["api-bdd", "api-integration", "api-unit", "code-quality-crap"]
UI = ["code-quality-crap", "ui-bdd", "ui-bombadil", "ui-quality"]


class RequiredCiTests(unittest.TestCase):
    def test_required_suites_for_files_mapping(self) -> None:
        cases: list[tuple[str, list[str], list[str]]] = [
            ("docs-only", ["README.md", "docs/guide.md", "polyweb-ui/README.md"], []),
            (
                "md-exclusions",
                [
                    "polyweb-landing/README.md",
                    "polyweb-provider-mock/README.md",
                    "scripts/ci/README.md",
                ],
                [],
            ),
            ("ui", ["polyweb-ui/src/App.tsx"], UI),
            ("landing", ["polyweb-landing/src/pages/index.astro"], ["ui-quality"]),
            ("backend", ["src/polyweb/routers/health.py"], BACKEND),
            (
                "backend-meta",
                ["alembic/versions/001.py", "pyproject.toml", "uv.lock", "scripts/crap_report.py"],
                BACKEND,
            ),
            ("ci-script", ["scripts/ci/check_required_ci.py"], ["api-unit"]),
            ("context-budget-json", ["scripts/ci/agent_context_budget.json"], []),
            ("unit-tests", ["tests/unit/test_sample.py"], ["api-unit"]),
            ("integration-tests", ["tests/integration/test_db.py"], ["api-integration"]),
            ("latency-tests", ["tests/integration/latency/test_p95.py"], ["api-latency"]),
            ("bdd-tests", ["tests/bdd/features/search.feature"], ["api-bdd"]),
            (
                "latency-module",
                ["src/polyweb/services/cache_policy.py"],
                sorted([*BACKEND, "api-latency"]),
            ),
            (
                "resilience-infra",
                ["src/polyweb/infrastructure/resilience.py"],
                sorted([*BACKEND, "api-latency", "formal-tla"]),
            ),
            (
                "resilience-svc-latency-only",
                ["src/polyweb/services/resilience.py"],
                sorted([*BACKEND, "api-latency"]),
            ),
            ("formal-tla", ["formal/tla/updater/ReleaseUpdater.tla"], ["formal-tla"]),
            (
                "formal-manifest",
                ["formal/tla/manifest.json"],
                ["api-unit", "formal-tla"],
            ),
            (
                "formal-module",
                ["src/polyweb/persistence/oauth_grants.py"],
                sorted([*BACKEND, "formal-tla"]),
            ),
            (
                "formal-settings-and-updater",
                [
                    "src/polyweb/services/settings.py",
                    "src/polyweb/services/secret_slots.py",
                    "src/polyweb/services/release_updater.py",
                ],
                sorted([*BACKEND, "formal-tla"]),
            ),
            (
                "formal-tracked-gap-router",
                ["src/polyweb/routers/settings.py"],
                sorted([*BACKEND, "formal-tla"]),
            ),
            (
                "non-formal-same-basename",
                ["src/polyweb/models/storage.py"],
                BACKEND,
            ),
            (
                "provider-mock",
                ["polyweb-provider-mock/src/app.py"],
                ["code-quality-crap", "provider-mock"],
            ),
            (
                "mixed",
                [
                    "./polyweb-ui/src/main.tsx",
                    "src/polyweb/services/execution.py",
                    "polyweb-provider-mock/src/server.py",
                ],
                sorted({*UI, *BACKEND, "api-latency", "formal-tla", "provider-mock"}),
            ),
        ]
        for name, paths, expected in cases:
            with self.subTest(name):
                actual = gate.required_suites_for_files(paths)
                self.assertEqual(actual, expected)
                self.assertTrue(gate.MANUAL_ONLY_SUITES.isdisjoint(actual))

        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp)
            with (
                mock.patch.object(gate, "ROOT", missing),
                mock.patch.object(gate, "_REPO_ROOT", missing),
            ):
                gate._FORMAL_PATHS_CACHE.clear()
                with self.assertRaises(FileNotFoundError):
                    gate._load_formal_watched_paths(missing)

    def test_crap_scopes_for_files_and_cli(self) -> None:
        cases: list[tuple[list[str], list[str]]] = [
            (["README.md", "polyweb-ui/README.md", "tests/bdd/a.feature"], []),
            (["src/polyweb/app.py"], ["backend"]),
            (["polyweb-ui/src/App.tsx"], ["ui"]),
            (["polyweb-provider-mock/src/app.py"], ["provider-mock"]),
            (["tests/integration/latency/test_p95.py"], []),
            (
                ["polyweb-ui/src/a.ts", "src/polyweb/a.py", "polyweb-provider-mock/src/a.py"],
                ["backend", "ui", "provider-mock"],
            ),
        ]
        for paths, expected in cases:
            with self.subTest(paths=paths):
                self.assertEqual(gate.crap_scopes_for_files(paths), expected)
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(
                gate.main(["--crap-scope", "--files", "polyweb-ui/src/a.ts", "src/polyweb/a.py"]), 0
            )
        self.assertEqual(out.getvalue().strip(), "backend,ui")

    def test_evaluate_gate_states(self) -> None:
        self.assertEqual(gate.evaluate_gate([], []).state, "success")
        statuses: list[dict[str, object]] = [
            {"context": "ci/woodpecker/manual/api-unit", "state": "success"},
            {"context": "ci/woodpecker/pull_request/api-bdd", "state": "success"},
            {"context": "ci/woodpecker/push/ui-quality", "state": "success"},
        ]
        ok = gate.evaluate_gate(["api-unit", "api-bdd", "ui-quality"], statuses)
        self.assertEqual(ok.state, "success")
        self.assertLessEqual(len(ok.description), 140)

        missing = gate.evaluate_gate(["api-unit", "api-integration"], statuses)
        self.assertEqual(missing.state, "pending")
        self.assertIn("api-integration", missing.description)

        failed = gate.evaluate_gate(
            ["api-unit", "api-integration", "api-bdd"],
            [
                {"context": "ci/woodpecker/manual/api-unit", "state": "failure"},
                {"context": "ci/woodpecker/manual/api-integration", "state": "error"},
                {"context": "ci/woodpecker/manual/api-bdd", "state": "pending"},
            ],
        )
        self.assertEqual(failed.state, "failure")
        self.assertIn("api-unit", failed.description)
        self.assertIn("api-integration", failed.description)

        override = gate.evaluate_gate(
            ["api-unit"],
            [{"context": "ci/woodpecker/manual/api-unit", "state": "failure"}],
            labels=[gate.OVERRIDE_LABEL],
        )
        self.assertEqual(override.state, "success")

        rerun = gate.evaluate_gate(
            ["api-unit"],
            [
                {
                    "context": "ci/woodpecker/push/api-unit",
                    "state": "failure",
                    "updated_at": "2026-12-17T10:00:00Z",
                },
                {
                    "context": "ci/woodpecker/manual/api-unit",
                    "state": "success",
                    "updated_at": "2026-12-17T11:00:00Z",
                },
            ],
        )
        self.assertEqual(rerun.state, "success")

    def test_formal_tla_noop_skip_status_satisfies_gate(self) -> None:
        for event in gate.WOODPECKER_EVENTS:
            with self.subTest(event=event):
                statuses: list[dict[str, object]] = [
                    {
                        "context": "ci/woodpecker/manual/api-unit/1",
                        "state": "success",
                        "updated_at": "2027-01-02T06:00:00Z",
                    },
                    {
                        "context": "ci/woodpecker/manual/api-unit/2",
                        "state": "success",
                        "updated_at": "2027-01-02T06:01:00Z",
                    },
                    {
                        "context": "ci/woodpecker/push/formal-tla",
                        "state": "failure",
                        "updated_at": "2027-01-02T05:55:00Z",
                    },
                    {
                        "context": f"ci/woodpecker/{event}/formal-tla",
                        "state": "success",
                        "description": "Pipeline succeeded",
                        "updated_at": "2027-01-02T06:02:00Z",
                    },
                ]
                decision = gate.evaluate_gate(["api-unit", "formal-tla"], statuses)
                self.assertEqual(decision.state, "success")
                self.assertEqual(decision.required_suites, ("api-unit", "formal-tla"))

    def test_sharded_woodpecker_contexts(self) -> None:
        def st(ctx: str, state: str, ts: str = "2027-01-01T10:00:00Z") -> dict[str, object]:
            return {"context": ctx, "state": state, "updated_at": ts}

        cases: list[tuple[str, list[dict[str, object]], str]] = [
            (
                "all-shards-pass",
                [
                    st("ci/woodpecker/manual/api-unit/1", "pending", "2027-01-01T10:00:00Z"),
                    st("ci/woodpecker/manual/api-unit/1", "success", "2027-01-01T10:05:00Z"),
                    st("ci/woodpecker/manual/api-unit/2", "success", "2027-01-01T10:04:00Z"),
                ],
                "success",
            ),
            (
                "shard-pending",
                [
                    st("ci/woodpecker/manual/api-unit/1", "success"),
                    st("ci/woodpecker/manual/api-unit/2", "pending"),
                ],
                "pending",
            ),
            (
                "shard-failure-and-error",
                [
                    st("ci/woodpecker/manual/api-unit/1", "success"),
                    st("ci/woodpecker/manual/api-unit/2", "failure"),
                    st("ci/woodpecker/manual/api-unit/3", "error"),
                    st("ci/woodpecker/manual/api-unit/4", "pending"),
                ],
                "failure",
            ),
            (
                "invalid-suffixes-ignored",
                [
                    st("ci/woodpecker/manual/api-unit/foo", "success"),
                    st("ci/woodpecker/manual/api-unit/0", "success"),
                    st("ci/woodpecker/manual/api-unit/01", "success"),
                    st("ci/woodpecker/manual/api-unit/1/2", "success"),
                    st("ci/woodpecker/manual/api-unit/²", "success"),
                ],
                "pending",
            ),
            (
                "newer-sharded-pending-beats-older-unsharded-success",
                [
                    st("ci/woodpecker/manual/api-unit", "success", "2027-01-01T10:00:00Z"),
                    st("ci/woodpecker/manual/api-unit/1", "success", "2027-01-01T11:02:00Z"),
                    st("ci/woodpecker/manual/api-unit/2", "pending", "2027-01-01T11:00:00Z"),
                ],
                "pending",
            ),
            (
                "newer-unsharded-success-beats-older-sharded-failure",
                [
                    st("ci/woodpecker/manual/api-unit/1", "success", "2027-01-01T10:01:00Z"),
                    st("ci/woodpecker/manual/api-unit/2", "failure", "2027-01-01T10:02:00Z"),
                    st("ci/woodpecker/manual/api-unit", "success", "2027-01-01T11:00:00Z"),
                ],
                "success",
            ),
            (
                "tie-timestamp-fails-closed",
                [
                    st("ci/woodpecker/manual/api-unit", "success", "2027-01-01T11:00:00Z"),
                    st("ci/woodpecker/manual/api-unit/1", "failure", "2027-01-01T11:00:00Z"),
                ],
                "failure",
            ),
            (
                "newer-sharded-manual-beats-older-sharded-push",
                [
                    st("ci/woodpecker/push/api-unit/1", "failure", "2027-01-01T10:00:00Z"),
                    st("ci/woodpecker/manual/api-unit/1", "success", "2027-01-01T11:00:00Z"),
                    st("ci/woodpecker/manual/api-unit/2", "success", "2027-01-01T11:01:00Z"),
                ],
                "success",
            ),
        ]
        for name, statuses, expected in cases:
            with self.subTest(name):
                self.assertEqual(gate.evaluate_gate(["api-unit"], statuses).state, expected)

    def test_status_event_filters_self_and_prs(self) -> None:
        sha = "a" * 40
        client = _FakeGitHubClient(
            files_by_pr={10: ["tests/unit/test_a.py"], 11: ["tests/unit/test_b.py"]},
            statuses_by_sha={
                sha: [{"context": "ci/woodpecker/manual/api-unit", "state": "success"}]
            },
            pulls_by_sha={
                sha: [
                    {
                        "number": 10,
                        "state": "open",
                        "base": {"ref": "main"},
                        "head": {"sha": sha},
                        "labels": [],
                    },
                    {
                        "number": 11,
                        "state": "closed",
                        "base": {"ref": "main"},
                        "head": {"sha": sha},
                        "labels": [],
                    },
                    {
                        "number": 12,
                        "state": "open",
                        "base": {"ref": "other"},
                        "head": {"sha": sha},
                        "labels": [],
                    },
                    {
                        "number": 13,
                        "state": "open",
                        "base": {"ref": "main"},
                        "head": {"sha": "b" * 40},
                        "labels": [],
                    },
                ]
            },
        )
        self.assertEqual(
            gate.handle_status_event(client, "org/repo", sha, status_context=gate.GATE_CONTEXT), []
        )
        self.assertEqual(client.calls, [])

        decisions = gate.handle_status_event(
            client, "org/repo", sha, status_context="ci/woodpecker/manual/api-unit"
        )
        self.assertEqual([(d.state,) for d in decisions], [("success",)])
        self.assertEqual(len(client.posted), 1)

        client.statuses_by_sha[sha].append(
            {
                "context": gate.GATE_CONTEXT,
                "state": decisions[0].state,
                "description": decisions[0].description,
            }
        )
        gate.sync_pr_gate(client, "org/repo", 10, sha)
        self.assertEqual(len(client.posted), 1)

    def test_cli_list_and_exit_codes(self) -> None:
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            self.assertEqual(
                gate.main(["--list", "--files", "polyweb-landing/src/a.ts", "tests/unit/t.py"]), 0
            )
        self.assertEqual(stdout.getvalue().splitlines(), ["api-unit", "ui-quality"])

        with redirect_stdout(io.StringIO()):
            self.assertEqual(
                gate.main(["--from-status-sha", "a" * 40, "--status-context", gate.GATE_CONTEXT]), 0
            )
        with redirect_stderr(io.StringIO()):
            self.assertEqual(gate.main([]), 2)
            self.assertEqual(gate.main(["--list"]), 2)
            self.assertEqual(gate.main(["--github-pr", "5"]), 2)
            with mock.patch.dict(os.environ, {}, clear=True):
                self.assertEqual(
                    gate.main(["--github-pr", "5", "--repo", "o/r", "--head-sha", "abc"]), 2
                )

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            for cmd in (
                ["git", "init", "-b", "main"],
                ["git", "config", "user.email", "ci@example.com"],
                ["git", "config", "user.name", "CI"],
            ):
                subprocess.run(cmd, cwd=repo, check=True, capture_output=True)
            (repo / "README.md").write_text("base\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            subprocess.run(
                ["git", "commit", "-m", "base"], cwd=repo, check=True, capture_output=True
            )
            subprocess.run(
                ["git", "checkout", "-b", "feat"], cwd=repo, check=True, capture_output=True
            )
            (repo / "formal" / "tla").mkdir(parents=True)
            (repo / "formal" / "tla" / "M.tla").write_text("MODULE M\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            subprocess.run(
                ["git", "commit", "-m", "tla"], cwd=repo, check=True, capture_output=True
            )

            out = io.StringIO()
            with mock.patch.object(gate, "ROOT", repo), redirect_stdout(out):
                self.assertEqual(gate.main(["--list", "--base", "main", "--head", "HEAD"]), 0)
            self.assertEqual(out.getvalue().splitlines(), ["formal-tla"])


if __name__ == "__main__":
    unittest.main()
