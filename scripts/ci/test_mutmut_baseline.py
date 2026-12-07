"""The api-mutation baseline: mutmut state packed into one report file and restored."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from typing import Any
from unittest.mock import patch

import fetch_mutmut_baseline
import mutmut_baseline
import mutmut_report

STATS = {
    "tests_by_mangled_function_name": {"polyweb.a.x__mutmut_orig": ["tests/unit/test_a.py::t"]},
    "duration_by_test": {"tests/unit/test_a.py::t": 0.1},
    "stats_time": 1.0,
    "function_hashes": {"polyweb.a.x": "h1"},
}
MEMBER = "test_reports/mutation/mutmut-baseline.json"


def meta(exit_codes: dict[str, int | None]) -> dict[str, Any]:
    return {
        "exit_code_by_key": exit_codes,
        "hash_by_function_name": {"x": "h1"},
        "durations_by_key": {},
        "estimated_durations_by_key": {},
    }


def mutmut_state(mutants: Path, metas: dict[str, dict[str, Any]]) -> None:
    """mutants/ as mutmut leaves it: stats, .meta files, and mutated sources."""
    mutants.mkdir(parents=True, exist_ok=True)
    (mutants / "mutmut-stats.json").write_text(json.dumps(STATS))
    for source, data in metas.items():
        path = mutants / f"{source}.meta"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))
        path.with_suffix("").write_text("# mutated source, never part of the baseline\n")


def checkout(root: Path, *sources: str) -> None:
    for source in sources:
        (root / source).parent.mkdir(parents=True, exist_ok=True)
        (root / source).write_text("def x(): ...\n")


def bundle(members: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in members.items():
            archive.writestr(name, content)
    return buffer.getvalue()


class PackUnpackTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_round_trip_restores_state_the_report_reads(self) -> None:
        metas = {
            "src/polyweb/a.py": meta({"polyweb.a.x__mutmut_1": 1, "polyweb.a.x__mutmut_2": 0}),
            "src/polyweb/sub/b.py": meta({"polyweb.sub.b.y__mutmut_1": 33}),
        }
        mutmut_state(self.root / "ci/mutants", metas)
        packed = json.loads(json.dumps(mutmut_baseline.pack(self.root / "ci/mutants")))

        checkout(self.root, *metas)
        restored = self.root / "mutants"
        self.assertEqual(mutmut_baseline.unpack(packed, restored, self.root), 2)

        self.assertEqual(json.loads((restored / "mutmut-stats.json").read_text()), STATS)
        for source, data in metas.items():
            self.assertEqual(json.loads((restored / f"{source}.meta").read_text()), data)
        self.assertEqual(
            mutmut_report.load_results(restored),
            mutmut_report.load_results(self.root / "ci/mutants"),
        )
        # mutmut regenerates mutated sources from the checkout; none are restored.
        self.assertEqual(sorted(p.name for p in restored.rglob("*.py")), [])

    def test_no_stats_means_no_baseline(self) -> None:
        # mutmut stopped before it saved stats: verdicts without test mapping are not reused.
        mutmut_state(self.root / "mutants", {"src/polyweb/a.py": meta({"k": 1})})
        (self.root / "mutants/mutmut-stats.json").unlink()
        self.assertIsNone(mutmut_baseline.pack(self.root / "mutants"))

    def test_interrupted_mutants_are_retested(self) -> None:
        # Exit code 2 is pytest stopped by SIGINT (the 100-minute budget), not a verdict.
        mutmut_state(self.root / "mutants", {"src/polyweb/a.py": meta({"a": 2, "b": 1})})
        packed = mutmut_baseline.pack(self.root / "mutants")
        assert packed is not None
        self.assertEqual(
            packed["meta"]["src/polyweb/a.py.meta"]["exit_code_by_key"], {"a": None, "b": 1}
        )

    def test_meta_of_a_deleted_source_is_not_restored(self) -> None:
        metas = {"src/polyweb/kept.py": meta({"k": 1}), "src/polyweb/gone.py": meta({"g": 0})}
        mutmut_state(self.root / "ci/mutants", metas)
        packed = mutmut_baseline.pack(self.root / "ci/mutants")
        checkout(self.root, "src/polyweb/kept.py")
        self.assertEqual(mutmut_baseline.unpack(packed, self.root / "mutants", self.root), 1)
        self.assertFalse((self.root / "mutants/src/polyweb/gone.py.meta").exists())

    def test_unsafe_meta_paths_are_rejected_before_anything_is_written(self) -> None:
        checkout(self.root, "src/polyweb/a.py")
        for key in (
            "../outside.py.meta",
            "src/../../outside.py.meta",
            "/etc/cron.d/x.py.meta",
            "src\\polyweb\\a.py.meta",
            "src/polyweb/a.py",
            "src/polyweb/a.py.spans",
            ".hidden/a.py.meta",
            "",
        ):
            with self.subTest(key=key):
                data = {
                    "schema_version": 1,
                    "stats": STATS,
                    "meta": {"src/polyweb/a.py.meta": meta({}), key: meta({})},
                }
                with self.assertRaises(mutmut_baseline.BaselineError):
                    mutmut_baseline.unpack(data, self.root / "mutants", self.root)
                self.assertFalse((self.root / "mutants").exists())

    def test_malformed_bundles_are_rejected(self) -> None:
        good = {"schema_version": 1, "stats": STATS, "meta": {}}
        for data in (
            [],
            {**good, "schema_version": 2},
            {**good, "stats": {}},
            {**good, "meta": []},
            {**good, "meta": {"src/polyweb/a.py.meta": {"exit_code_by_key": []}}},
            {key: value for key, value in good.items() if key != "meta"},
        ):
            with self.subTest(data=data), self.assertRaises(mutmut_baseline.BaselineError):
                mutmut_baseline.parse(data)


class FakeGitea:
    def __init__(self, versions: dict[str, bytes]) -> None:
        self.versions = versions  # newest first, like Gitea's listing
        self.downloads: list[str] = []

    def get(self, path: str, token: str) -> bytes:
        assert token == "credential"
        if path.startswith("/api/v1/packages/polyweb/generic/polyweb-api-mutation?"):
            return json.dumps([{"version": name} for name in self.versions]).encode()
        prefix = "/api/packages/polyweb/generic/polyweb-api-mutation/"
        assert path.startswith(prefix) and path.endswith("/reports.zip"), path
        version = path.removeprefix(prefix).removesuffix("/reports.zip")
        self.downloads.append(version)
        return self.versions[version]


class FetchTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        checkout(self.root, "src/polyweb/a.py")
        self.baseline = {
            "schema_version": 1,
            "stats": STATS,
            "meta": {"src/polyweb/a.py.meta": meta({"polyweb.a.x__mutmut_1": 1})},
        }

    def fetch(self, gitea: FakeGitea) -> tuple[str, int] | None:
        return fetch_mutmut_baseline.fetch(
            self.root / "mutants", self.root, "credential", gitea.get
        )

    def test_restores_the_newest_upload_that_holds_a_baseline(self) -> None:
        gitea = FakeGitea(
            {
                "pipeline-12-r0-20": bundle({"mutation-tests.log": b"CI_TIME_LIMIT_EXCEEDED"}),
                "pipeline-11-r0-10": bundle({MEMBER: json.dumps(self.baseline).encode()}),
                "pipeline-10-r0-5": bundle({MEMBER: b"never read"}),
            }
        )
        self.assertEqual(self.fetch(gitea), ("pipeline-11-r0-10", 1))
        self.assertEqual(gitea.downloads, ["pipeline-12-r0-20", "pipeline-11-r0-10"])
        self.assertTrue((self.root / "mutants/src/polyweb/a.py.meta").is_file())

    def test_no_upload_with_a_baseline(self) -> None:
        gitea = FakeGitea({"pipeline-445-r0-1": bundle({"test_reports/mutation/summary.md": b""})})
        self.assertIsNone(self.fetch(gitea))
        self.assertFalse((self.root / "mutants").exists())

    def test_corrupt_baseline_raises_and_writes_nothing(self) -> None:
        for content in (b"{not json", b"[]", json.dumps({**self.baseline, "stats": 1}).encode()):
            with self.subTest(content=content):
                gitea = FakeGitea({"pipeline-1-r0-1": bundle({MEMBER: content})})
                with self.assertRaises((mutmut_baseline.BaselineError, ValueError)):
                    self.fetch(gitea)
                self.assertFalse((self.root / "mutants").exists())

    def run_main(self, environment: dict[str, str]) -> tuple[int, str]:
        with (
            patch.dict("os.environ", environment, clear=True),
            patch("builtins.print") as said,
            patch.object(fetch_mutmut_baseline.Path, "cwd", return_value=self.root),
        ):
            status = fetch_mutmut_baseline.main([str(self.root / "mutants")])
        return status, said.call_args.args[0]

    def test_full_run_switch_fetches_nothing(self) -> None:
        with patch.object(fetch_mutmut_baseline, "fetch") as fetch:
            status, said = self.run_main(
                {"API_MUTATION_FULL": "true", "GITEA_DOWNLOAD_TOKEN": "credential"}
            )
        self.assertEqual(status, 0)
        self.assertIn("API_MUTATION_FULL=true", said)
        fetch.assert_not_called()

    def test_main_never_fails_the_step(self) -> None:
        status, said = self.run_main({})
        self.assertEqual(status, 0)
        self.assertIn("GITEA_DOWNLOAD_TOKEN is missing", said)
        for error in (
            mutmut_baseline.BaselineError("bad meta path"),
            json.JSONDecodeError("bad", "", 0),
            zipfile.BadZipFile("bad zip"),
            OSError("no route"),
        ):
            with (
                self.subTest(error=error),
                patch.object(fetch_mutmut_baseline, "fetch", side_effect=error),
            ):
                status, said = self.run_main({"GITEA_DOWNLOAD_TOKEN": "credential"})
                self.assertEqual(status, 0)
                self.assertIn("mutmut will test every mutant", said)

    def test_main_reports_the_restored_baseline(self) -> None:
        gitea = FakeGitea({"pipeline-11-r0-10": bundle({MEMBER: json.dumps(self.baseline)})})
        with patch.object(fetch_mutmut_baseline.fetch_baseline, "gitea_get", gitea.get):
            status, said = self.run_main({"GITEA_DOWNLOAD_TOKEN": "credential"})
        self.assertEqual(status, 0)
        self.assertIn("pipeline-11-r0-10", said)
        self.assertIn("1 source files", said)

    def test_main_rejects_extra_arguments(self) -> None:
        with patch("builtins.print"):
            self.assertEqual(fetch_mutmut_baseline.main([]), 2)


class ReportWritesBaselineTests(unittest.TestCase):
    def test_report_publishes_the_baseline_next_to_the_summary(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            mutmut_state(root / "mutants", {"src/polyweb/a.py": meta({"a": 1})})
            with (
                patch.object(mutmut_report, "survivor_diffs", return_value=""),
                patch("builtins.print"),
            ):
                mutmut_report.main(["--mutants-dir", str(root / "mutants"), "--out", str(root)])
            data = json.loads((root / "mutmut-baseline.json").read_text())
            self.assertEqual(data, mutmut_baseline.pack(root / "mutants"))


if __name__ == "__main__":
    unittest.main()
