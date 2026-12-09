"""The api-mutation baseline: mutmut state packed into one report file and restored."""

from __future__ import annotations

import functools
import io
import json
import os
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


def every(source: str) -> bool:
    return True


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
        packed = json.loads(json.dumps(mutmut_baseline.pack(self.root / "ci/mutants", every)))

        checkout(self.root, *metas)
        restored = self.root / "mutants"
        self.assertEqual(mutmut_baseline.unpack(packed, restored, self.root), 2)

        self.assertEqual(json.loads((restored / "mutmut-stats.json").read_text()), STATS)
        for source, data in metas.items():
            self.assertEqual(json.loads((restored / f"{source}.meta").read_text()), data)
        self.assertEqual(
            mutmut_report.load_results(restored, every),
            mutmut_report.load_results(self.root / "ci/mutants", every),
        )
        # mutmut regenerates mutated sources from the checkout; none are restored.
        self.assertEqual(sorted(p.name for p in restored.rglob("*.py")), [])

    def test_no_stats_means_no_baseline(self) -> None:
        # mutmut stopped before it saved stats: verdicts without test mapping are not reused.
        mutmut_state(self.root / "mutants", {"src/polyweb/a.py": meta({"k": 1})})
        (self.root / "mutants/mutmut-stats.json").unlink()
        self.assertIsNone(mutmut_baseline.pack(self.root / "mutants", every))

    def test_interrupted_mutants_are_retested(self) -> None:
        # Exit code 2 is pytest stopped by SIGINT (the 100-minute budget), not a verdict.
        mutmut_state(self.root / "mutants", {"src/polyweb/a.py": meta({"a": 2, "b": 1})})
        packed = mutmut_baseline.pack(self.root / "mutants", every)
        assert packed is not None
        self.assertEqual(
            packed["meta"]["src/polyweb/a.py.meta"]["exit_code_by_key"], {"a": None, "b": 1}
        )

    def test_meta_of_a_deleted_source_is_not_restored(self) -> None:
        metas = {"src/polyweb/kept.py": meta({"k": 1}), "src/polyweb/gone.py": meta({"g": 0})}
        mutmut_state(self.root / "ci/mutants", metas)
        packed = mutmut_baseline.pack(self.root / "ci/mutants", every)
        checkout(self.root, "src/polyweb/kept.py")
        self.assertEqual(mutmut_baseline.unpack(packed, self.root / "mutants", self.root), 1)
        self.assertFalse((self.root / "mutants/src/polyweb/gone.py.meta").exists())

    def test_sources_mutmut_no_longer_mutates_are_left_out(self) -> None:
        # A do_not_mutate change: the old verdicts of an excluded file must not live on.
        metas = {"src/polyweb/kept.py": meta({"k": 1}), "src/polyweb/excluded.py": meta({"e": 0})}
        mutmut_state(self.root / "mutants", metas)
        packed = mutmut_baseline.pack(self.root / "mutants", lambda s: s.endswith("kept.py"))
        assert packed is not None
        self.assertEqual(list(packed["meta"]), ["src/polyweb/kept.py.meta"])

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


def upload(branch: str | None, baseline: object | bytes | None) -> bytes:
    """A reports.zip as upload_gitea.py writes it; no metadata when branch is None."""
    members = {}
    if branch is not None:
        members["ci-metadata.json"] = json.dumps({"CI_COMMIT_BRANCH": branch}).encode()
    if isinstance(baseline, bytes):
        members[MEMBER] = baseline
    elif baseline is not None:
        members[MEMBER] = json.dumps(baseline).encode()
    return bundle(members)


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

    def fetch(self, gitea: FakeGitea, branch: str = "fix/x") -> tuple[str, str, int] | None:
        return fetch_mutmut_baseline.fetch(
            self.root / "mutants", self.root, branch, "credential", gitea.get
        )

    def test_prefers_the_newest_baseline_of_the_same_branch(self) -> None:
        gitea = FakeGitea(
            {
                "pipeline-13-r0-30": upload("other", self.baseline),
                "pipeline-12-r0-20": upload("main", self.baseline),
                "pipeline-11-r0-10": upload("fix/x", None),  # stopped before a baseline
                "pipeline-10-r0-5": upload("fix/x", self.baseline),
                "pipeline-9-r0-1": upload("fix/x", b"never read"),
            }
        )
        self.assertEqual(self.fetch(gitea), ("pipeline-10-r0-5", "fix/x", 1))
        self.assertNotIn("pipeline-9-r0-1", gitea.downloads)
        self.assertTrue((self.root / "mutants/src/polyweb/a.py.meta").is_file())

    def test_falls_back_to_the_newest_main_baseline(self) -> None:
        gitea = FakeGitea(
            {
                "pipeline-13-r0-30": upload("other", self.baseline),
                "pipeline-12-r0-20": upload("main", self.baseline),
                "pipeline-11-r0-10": upload("main", b"never restored"),
                "pipeline-445-r0-1": upload(None, self.baseline),  # before ci-metadata
            }
        )
        self.assertEqual(self.fetch(gitea), ("pipeline-12-r0-20", "main", 1))

    def test_main_uses_main_baselines_only(self) -> None:
        gitea = FakeGitea(
            {
                "pipeline-13-r0-30": upload("fix/x", self.baseline),
                "pipeline-12-r0-20": upload("main", self.baseline),
            }
        )
        self.assertEqual(self.fetch(gitea, "main"), ("pipeline-12-r0-20", "main", 1))
        gitea = FakeGitea({"pipeline-13-r0-30": upload("fix/x", self.baseline)})
        self.assertIsNone(self.fetch(gitea, "main"))

    def test_scan_is_bounded(self) -> None:
        gitea = FakeGitea({f"pipeline-{n}-r0-{n}": upload("other", None) for n in range(60, 0, -1)})
        self.assertIsNone(self.fetch(gitea))
        self.assertEqual(len(gitea.downloads), fetch_mutmut_baseline.MAX_SCANNED)

    def test_no_upload_with_a_baseline(self) -> None:
        gitea = FakeGitea({"pipeline-445-r0-1": upload("fix/x", None)})
        self.assertIsNone(self.fetch(gitea))
        self.assertFalse((self.root / "mutants").exists())

    def test_corrupt_baseline_raises_and_writes_nothing(self) -> None:
        for content in (b"{not json", b"[]", json.dumps({**self.baseline, "stats": 1}).encode()):
            with self.subTest(content=content):
                gitea = FakeGitea({"pipeline-1-r0-1": upload("fix/x", content)})
                with self.assertRaises(ValueError):
                    self.fetch(gitea)
                self.assertFalse((self.root / "mutants").exists())

    def test_oversize_baseline_is_refused_by_name(self) -> None:
        gitea = FakeGitea({"pipeline-1-r0-1": upload("fix/x", self.baseline)})
        with (
            patch.object(fetch_mutmut_baseline.fetch_baseline, "MAX_REPORT_BYTES", 10),
            self.assertRaisesRegex(mutmut_baseline.BaselineError, "pipeline-1-r0-1.*exceeds 10"),
        ):
            self.fetch(gitea)
        self.assertFalse((self.root / "mutants").exists())

    def run_main(self, environment: dict[str, str], gitea: FakeGitea | None = None) -> str:
        """Run the step; return what it printed, after checking it exited 0."""
        fetch = functools.partial(fetch_mutmut_baseline.fetch, get=(gitea or FakeGitea({})).get)
        with (
            patch.dict("os.environ", environment, clear=True),
            patch("builtins.print") as said,
            patch.object(fetch_mutmut_baseline.Path, "cwd", return_value=self.root),
            patch.object(fetch_mutmut_baseline, "fetch", fetch),
        ):
            self.assertEqual(fetch_mutmut_baseline.main([str(self.root / "mutants")]), 0)
        return said.call_args.args[0]

    def recorded(self) -> dict[str, Any]:
        return json.loads((self.root / "mutants" / mutmut_baseline.SOURCE_RECORD).read_text())

    def test_full_run_switch_fetches_nothing(self) -> None:
        gitea = FakeGitea({"pipeline-1-r0-1": upload("fix/x", self.baseline)})
        said = self.run_main(
            {
                "API_MUTATION_FULL": "true",
                "GITEA_DOWNLOAD_TOKEN": "credential",
                "CI_COMMIT_BRANCH": "fix/x",
            },
            gitea,
        )
        self.assertIn("API_MUTATION_FULL=true", said)
        self.assertEqual(gitea.downloads, [])
        self.assertEqual(self.recorded(), {"baseline": None, "reason": "API_MUTATION_FULL=true"})

    def test_main_never_fails_the_step_and_says_why(self) -> None:
        said = self.run_main({})
        self.assertIn("GITEA_DOWNLOAD_TOKEN is missing", said)
        self.assertIsNone(self.recorded()["baseline"])
        gitea = FakeGitea({"pipeline-1-r0-1": upload("fix/x", self.baseline)})
        with patch.object(fetch_mutmut_baseline.fetch_baseline, "MAX_REPORT_BYTES", 10):
            said = self.run_main(
                {"GITEA_DOWNLOAD_TOKEN": "credential", "CI_COMMIT_BRANCH": "fix/x"}, gitea
            )
        self.assertIn("no baseline (pipeline-1-r0-1:", said)
        self.assertIn("exceeds 10 bytes", said)
        self.assertIn("mutmut will test every mutant", said)
        for error in (
            json.JSONDecodeError("bad", "", 0),
            zipfile.BadZipFile("bad zip"),
            OSError("no route"),
        ):
            with (
                self.subTest(error=error),
                patch.object(
                    fetch_mutmut_baseline.fetch_baseline, "candidate_versions", side_effect=error
                ),
            ):
                said = self.run_main({"GITEA_DOWNLOAD_TOKEN": "credential"})
                self.assertIn(str(error), said)
                self.assertIn("mutmut will test every mutant", said)

    def test_main_records_the_restored_baseline(self) -> None:
        gitea = FakeGitea({"pipeline-11-r0-10": upload("main", self.baseline)})
        said = self.run_main(
            {"GITEA_DOWNLOAD_TOKEN": "credential", "CI_COMMIT_BRANCH": "fix/x"}, gitea
        )
        self.assertIn("pipeline-11-r0-10", said)
        self.assertEqual(
            self.recorded(), {"baseline": "pipeline-11-r0-10", "branch": "main", "files": 1}
        )

    def test_main_rejects_extra_arguments(self) -> None:
        with patch("builtins.print"):
            self.assertEqual(fetch_mutmut_baseline.main([]), 2)


class ReportTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def report(self, keep: Any = every) -> dict[str, Any]:
        with (
            patch.object(mutmut_report, "survivor_diffs", return_value=""),
            patch.object(mutmut_report, "mutated_by_mutmut", keep),
            patch("builtins.print"),
        ):
            mutmut_report.main(
                ["--mutants-dir", str(self.root / "mutants"), "--out", str(self.root)]
            )
        return json.loads((self.root / "summary.json").read_text())

    def test_report_publishes_the_baseline_next_to_the_summary(self) -> None:
        mutmut_state(self.root / "mutants", {"src/polyweb/a.py": meta({"a": 1})})
        self.report()
        data = json.loads((self.root / "mutmut-baseline.json").read_text())
        self.assertEqual(data, mutmut_baseline.pack(self.root / "mutants", every))

    def test_excluded_sources_leave_report_and_baseline(self) -> None:
        metas = {"src/polyweb/kept.py": meta({"k": 1}), "src/polyweb/excluded.py": meta({"e": 0})}
        mutmut_state(self.root / "mutants", metas)
        summary = self.report(lambda source: source == "src/polyweb/kept.py")
        self.assertEqual([entry["file"] for entry in summary["files"]], ["src/polyweb/kept.py"])
        self.assertEqual(summary["mutants"], 1)
        baseline = json.loads((self.root / "mutmut-baseline.json").read_text())
        self.assertEqual(list(baseline["meta"]), ["src/polyweb/kept.py.meta"])

    def test_summary_names_the_baseline_the_run_started_from(self) -> None:
        mutmut_state(self.root / "mutants", {"src/polyweb/a.py": meta({"a": 1})})
        record = {"baseline": "pipeline-446-r0-1", "branch": "main", "files": 151}
        (self.root / "mutants" / mutmut_baseline.SOURCE_RECORD).write_text(json.dumps(record))
        self.assertEqual(self.report()["baseline"], record)
        markdown = (self.root / "summary.md").read_text()
        self.assertIn("Incremental run from pipeline-446-r0-1 (main)", markdown)
        self.assertIn("no tests", markdown.split("Incremental run", 1)[1].split("\n\n", 1)[0])

    def test_summary_says_full_run(self) -> None:
        mutmut_state(self.root / "mutants", {"src/polyweb/a.py": meta({"a": 1})})
        record = {"baseline": None, "reason": "API_MUTATION_FULL=true"}
        (self.root / "mutants" / mutmut_baseline.SOURCE_RECORD).write_text(json.dumps(record))
        self.assertEqual(self.report()["baseline"], record)
        self.assertIn(
            "Full run, no baseline (API_MUTATION_FULL=true)", (self.root / "summary.md").read_text()
        )

    def test_summary_without_a_record_says_so(self) -> None:
        mutmut_state(self.root / "mutants", {"src/polyweb/a.py": meta({"a": 1})})
        self.assertIsNone(self.report()["baseline"]["baseline"])
        self.assertIn("unknown", (self.root / "summary.md").read_text())


class MutatedByMutmutTests(unittest.TestCase):
    """The predicate asks mutmut's own config, read from pyproject.toml in the cwd."""

    def test_follows_source_paths_and_do_not_mutate(self) -> None:
        from mutmut.configuration import reset_config

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "pyproject.toml").write_text(
                '[tool.mutmut]\nsource_paths = ["src/pkg/"]\n'
                'do_not_mutate = ["src/pkg/migrations/*"]\n'
            )
            checkout(root, "src/pkg/a.py", "src/pkg/migrations/m.py", "other/b.py")
            cwd = Path.cwd()
            reset_config()
            self.addCleanup(reset_config)
            os.chdir(root)
            try:
                self.assertTrue(mutmut_report.mutated_by_mutmut("src/pkg/a.py"))
                self.assertFalse(mutmut_report.mutated_by_mutmut("src/pkg/migrations/m.py"))
                self.assertFalse(mutmut_report.mutated_by_mutmut("other/b.py"))
                self.assertFalse(mutmut_report.mutated_by_mutmut("src/pkg/deleted.py"))
            finally:
                os.chdir(cwd)


if __name__ == "__main__":
    unittest.main()
