"""Unit tests for scripts/ci/check_formal_drift.py."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_formal_drift as drift
import check_required_ci as gate


def _write_minimal_repo(repo: Path) -> None:
    (repo / "formal" / "tla" / "demo").mkdir(parents=True, exist_ok=True)
    (repo / ".woodpecker").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "polyweb" / "services").mkdir(parents=True, exist_ok=True)

    for rel in (
        "formal/tla/demo/Demo.tla",
        "formal/tla/demo/Demo.cfg",
        "formal/tla/demo/Demo.statechart.md",
        "formal/tla/demo/DemoMutant.tla",
        "formal/tla/demo/DemoMutant.cfg",
    ):
        (repo / rel).write_text("---- MODULE Demo ----\n====\n", encoding="utf-8")

    (repo / "formal" / "tla" / "run-tlc.sh").write_text(
        'MODELS=(\n  "demo/Demo"\n)\nEXTRA_MUTANTS=(\n)\n',
        encoding="utf-8",
    )
    (repo / ".woodpecker" / "formal-tla.yaml").write_text(
        "when:\n  - event: push\n    path:\n      include:\n"
        '        - "formal/**"\n'
        '        - "src/polyweb/services/demo.py"\n',
        encoding="utf-8",
    )
    (repo / "src" / "polyweb" / "services" / "demo.py").write_text(
        "class DemoService:\n"
        "    def update(self, store):\n"
        "        return store.create_slot_in_session('k', 'v')\n",
        encoding="utf-8",
    )
    manifest = {
        "schema": "polyweb.formal-tla-manifest/1",
        "models": {
            "Demo": {
                "spec": "formal/tla/demo/Demo.tla",
                "cfg": "formal/tla/demo/Demo.cfg",
                "statechart": "formal/tla/demo/Demo.statechart.md",
                "mutants": ["DemoMutant"],
                "clock_and_lease_mechanisms": [],
                "covered_symbols": {
                    "src/polyweb/services/demo.py": ["DemoService.update"],
                },
            }
        },
        "governed_sinks": {
            "create_slot_in_session": {
                "models": ["Demo"],
                "description": "Vault slot write",
                "callers": [
                    {
                        "path": "src/polyweb/services/demo.py",
                        "caller": "DemoService.update",
                        "status": "modeled",
                        "model": "Demo",
                    }
                ],
            }
        },
    }
    (repo / "formal" / "tla" / "manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )


class FormalDriftTests(unittest.TestCase):
    def test_live_repo_passes_and_matches_required_ci(self) -> None:
        report = drift.check(drift.ROOT)
        self.assertEqual(report.violations, (), f"Unexpected violations: {report.violations}")
        self.assertEqual(report.models_checked, 10)
        self.assertGreaterEqual(report.sinks_checked, 35)
        self.assertGreater(report.files_scanned, 50)

        manifest = drift.load_manifest(drift.ROOT)
        watched = drift.watched_paths_from_manifest(manifest)
        self.assertIn("src/polyweb/services/settings.py", watched)
        self.assertIn("src/polyweb/services/secret_slots.py", watched)
        self.assertIn("src/polyweb/infrastructure/encrypted_store.py", watched)
        self.assertIn("src/polyweb/services/release_updater.py", watched)
        self.assertIn("src/polyweb/services/execution_legs.py", watched)
        for path in watched:
            self.assertIn("formal-tla", gate.required_suites_for_files([path]), path)

    def test_detects_unregistered_and_stale_writers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _write_minimal_repo(repo)
            self.assertEqual(drift.check(repo).violations, ())

            # Drift class #2: new unmodeled writer invokes a governed vault sink.
            (repo / "src" / "polyweb" / "services" / "storage_admin.py").write_text(
                "class StorageAdminService:\n"
                "    def rotate(self, store):\n"
                "        store.create_slot_in_session('k2', 'v2')\n",
                encoding="utf-8",
            )
            report = drift.check(repo)
            self.assertEqual(
                [(v.rule, v.path) for v in report.violations],
                [("unregistered-writer", "src/polyweb/services/storage_admin.py")],
            )

            # Remove the registered call -> stale-writer caught.
            (repo / "src" / "polyweb" / "services" / "storage_admin.py").unlink()
            (repo / "src" / "polyweb" / "services" / "demo.py").write_text(
                "class DemoService:\n    def update(self, store):\n        return None\n",
                encoding="utf-8",
            )
            stale = drift.check(repo)
            self.assertEqual(
                [(v.rule, v.path) for v in stale.violations],
                [("stale-writer", "src/polyweb/services/demo.py")],
            )

    def test_detects_missing_symbol_runner_parity_and_ci_trigger_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _write_minimal_repo(repo)

            # Rename pinned method.
            (repo / "src" / "polyweb" / "services" / "demo.py").write_text(
                "class DemoService:\n"
                "    def renamed(self, store):\n"
                "        return store.create_slot_in_session('k', 'v')\n",
                encoding="utf-8",
            )
            rules = {v.rule for v in drift.check(repo).violations}
            self.assertIn("missing-symbol", rules)
            self.assertIn("unregistered-writer", rules)
            self.assertIn("stale-writer", rules)

            # Restore file, break run-tlc.sh parity and workflow trigger.
            _write_minimal_repo(repo)
            (repo / "formal" / "tla" / "run-tlc.sh").write_text(
                'MODELS=(\n)\nEXTRA_MUTANTS=(\n  "GhostMutant"\n)\n',
                encoding="utf-8",
            )
            (repo / ".woodpecker" / "formal-tla.yaml").write_text(
                'when:\n  - event: push\n    path:\n      include:\n        - "formal/**"\n',
                encoding="utf-8",
            )
            rules2 = {v.rule for v in drift.check(repo).violations}
            self.assertIn("runner-parity", rules2)
            self.assertIn("ci-trigger-drift", rules2)

    def test_accepts_intellici_directive_and_optional_depends_on(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _write_minimal_repo(repo)
            header = (
                "# intellici: skip-if-upstream-passed=api-unit "
                "scope=formal/**,.woodpecker/formal-tla.yaml\n"
                "depends_on:\n"
                "  - name: api-unit\n"
                "    optional: true\n\n"
            )
            wf = repo / ".woodpecker" / "formal-tla.yaml"
            wf.write_text(header + wf.read_text(encoding="utf-8"), encoding="utf-8")
            self.assertEqual(drift.check(repo).violations, ())

            wf.write_text(
                header
                + "when:\n  - event: push\n    path:\n      include:\n"
                + '        - "formal/**"\n',
                encoding="utf-8",
            )
            self.assertEqual([v.rule for v in drift.check(repo).violations], ["ci-trigger-drift"])

    def test_detects_commented_runner_entries_and_unregistered_tla_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _write_minimal_repo(repo)

            # B2: commented-out entry in run-tlc.sh fails runner-parity with repo-relative path.
            (repo / "formal" / "tla" / "run-tlc.sh").write_text(
                'MODELS=(\n  # "demo/Demo"\n)\nEXTRA_MUTANTS=(\n)\n',
                encoding="utf-8",
            )
            r_comment = drift.check(repo)
            parity = [v for v in r_comment.violations if v.rule == "runner-parity"]
            self.assertTrue(parity)
            self.assertTrue(all(v.path == "formal/tla/run-tlc.sh" for v in parity))

            # B3: orphaned/unregistered .tla file under formal/tla/ must fail unregistered-spec.
            _write_minimal_repo(repo)
            (repo / "formal" / "tla" / "demo" / "Orphan.tla").write_text(
                "---- MODULE Orphan ----\n====\n", encoding="utf-8"
            )
            r_orphan = drift.check(repo)
            self.assertEqual(
                [(v.rule, v.path) for v in r_orphan.violations],
                [("unregistered-spec", "formal/tla/demo/Orphan.tla")],
            )

    def test_rejects_invalid_sink_models_and_duplicate_callers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _write_minimal_repo(repo)
            mpath = repo / "formal" / "tla" / "manifest.json"
            data = json.loads(mpath.read_text(encoding="utf-8"))
            caller = data["governed_sinks"]["create_slot_in_session"]["callers"][0]
            data["governed_sinks"]["create_slot_in_session"]["callers"].append(dict(caller))
            mpath.write_text(json.dumps(data), encoding="utf-8")
            rules = {v.rule for v in drift.check(repo).violations}
            self.assertIn("invalid-caller-entry", rules)

            data["governed_sinks"]["create_slot_in_session"]["models"] = ["NoSuchModel"]
            mpath.write_text(json.dumps(data), encoding="utf-8")
            rules2 = {v.rule for v in drift.check(repo).violations}
            self.assertIn("invalid-sink-entry", rules2)

    def test_diff_advisory_flags_clock_lease_and_strict_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _write_minimal_repo(repo)
            for cmd in (
                ["git", "init", "-b", "main"],
                ["git", "config", "user.email", "ci@example.com"],
                ["git", "config", "user.name", "CI"],
                ["git", "add", "."],
                ["git", "commit", "-m", "base"],
                ["git", "checkout", "-b", "feat"],
            ):
                subprocess.run(cmd, cwd=repo, check=True, capture_output=True)

            # Drift class #1 signal: adds wall-clock lease TTL without updating formal/tla/.
            (repo / "src" / "polyweb" / "services" / "demo.py").write_text(
                "from datetime import timedelta\n"
                "class DemoService:\n"
                "    def update(self, store, clock):\n"
                "        lease_expires_at = clock() + timedelta(seconds=30)\n"
                "        return store.create_slot_in_session('k', str(lease_expires_at))\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            subprocess.run(
                ["git", "commit", "-m", "add lease"], cwd=repo, check=True, capture_output=True
            )

            json_out = repo / "out" / "drift.json"
            md_out = repo / "out" / "summary.md"
            out = io.StringIO()
            with redirect_stdout(out):
                rc = drift.main(
                    [
                        "--root",
                        str(repo),
                        "--base",
                        "main",
                        "--head",
                        "HEAD",
                        "--json-out",
                        str(json_out),
                        "--markdown-summary-out",
                        str(md_out),
                    ]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(json_out.read_text(encoding="utf-8"))
            self.assertEqual(payload["diff_advisory"]["affected_models"], ["Demo"])
            self.assertFalse(payload["diff_advisory"]["formal_touched"])
            self.assertTrue(payload["diff_advisory"]["clock_lease_hits"])
            md_text = md_out.read_text(encoding="utf-8")
            self.assertIn("Clock/lease primitives touched", md_text)
            self.assertIn("`Demo`", md_text)

            # With --strict-sync enabled, missing formal/tla/ edit fails exit 1.
            strict_out = io.StringIO()
            with redirect_stdout(strict_out):
                strict_rc = drift.main(
                    ["--root", str(repo), "--base", "main", "--head", "HEAD", "--strict-sync"]
                )
            self.assertEqual(strict_rc, 1)
            self.assertIn("sync-missing", strict_out.getvalue())

    def test_invalid_manifest_and_missing_manifest_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            err = io.StringIO()
            with redirect_stderr(err):
                self.assertEqual(drift.main(["--root", str(repo)]), 2)

            _write_minimal_repo(repo)
            mpath = repo / "formal" / "tla" / "manifest.json"
            data = json.loads(mpath.read_text(encoding="utf-8"))
            data["governed_sinks"]["create_slot_in_session"]["callers"][0] = {
                "path": "src/polyweb/services/demo.py",
                "caller": "DemoService.update",
                "status": "exempt",
                "reason": "",
            }
            mpath.write_text(json.dumps(data), encoding="utf-8")
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(drift.main(["--root", str(repo)]), 1)
            self.assertIn("invalid-caller-entry", out.getvalue())


if __name__ == "__main__":
    unittest.main()
