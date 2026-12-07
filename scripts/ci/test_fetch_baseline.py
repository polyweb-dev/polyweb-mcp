"""Baseline selection for incremental ui-mutation runs, against a fake Gitea."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import fetch_baseline
import upload_gitea

REPORT = {"schemaVersion": "1.0", "files": {}, "testFiles": {}}


def bundle(members: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in members.items():
            archive.writestr(name, content)
    return buffer.getvalue()


def report_member(shard: str, name: str = "incremental.json") -> str:
    return f"polyweb-ui/coverage/stryker/{shard}/{name}"


class FakeGitea:
    def __init__(self, versions: dict[str, bytes]) -> None:
        # Insertion order is newest first, like Gitea's listing.
        self.versions = versions
        self.downloads: list[str] = []

    def get(self, path: str, token: str) -> bytes:
        assert token == "credential"
        if path.startswith("/api/v1/packages/polyweb/generic/polyweb-ui-mutation?"):
            return json.dumps([{"version": name} for name in self.versions]).encode()
        prefix = "/api/packages/polyweb/generic/polyweb-ui-mutation/"
        assert path.startswith(prefix) and path.endswith("/reports.zip"), path
        version = path.removeprefix(prefix).removesuffix("/reports.zip")
        self.downloads.append(version)
        return self.versions[version]


class FetchBaselineTests(unittest.TestCase):
    def fetch(self, gitea: FakeGitea, shard: str = "rest") -> tuple[str | None, bytes | None]:
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "coverage" / "incremental.json"
            version = fetch_baseline.fetch(shard, destination, "credential", gitea.get)
            return version, destination.read_bytes() if destination.exists() else None

    def test_takes_the_newest_report_of_the_same_shard(self) -> None:
        newest = json.dumps({**REPORT, "id": "newest"}).encode()
        gitea = FakeGitea(
            {
                "pipeline-12-r0-features-core-30": bundle(
                    {report_member("features-core"): json.dumps(REPORT).encode()}
                ),
                "pipeline-12-r0-rest-20": bundle({report_member("rest"): newest}),
                "pipeline-11-r0-rest-10": bundle({report_member("rest"): b"{}"}),
            }
        )
        version, report = self.fetch(gitea)
        self.assertEqual(version, "pipeline-12-r0-rest-20")
        self.assertEqual(report, newest)
        self.assertEqual(gitea.downloads, ["pipeline-12-r0-rest-20"])

    def test_skips_a_run_that_left_no_report(self) -> None:
        # A shard stopped by the time limit uploads its log but no report.
        gitea = FakeGitea(
            {
                "pipeline-12-r0-rest-20": bundle({"ui-mutation.log": b"CI_TIME_LIMIT_EXCEEDED"}),
                "pipeline-11-r0-rest-10": bundle(
                    {report_member("rest", "mutation.json"): json.dumps(REPORT).encode()}
                ),
            }
        )
        version, report = self.fetch(gitea)
        self.assertEqual(version, "pipeline-11-r0-rest-10")
        self.assertEqual(json.loads(report or b""), REPORT)

    def test_uploads_without_a_shard_in_the_name_are_searched_by_content(self) -> None:
        # Versions from before CI_ARTIFACT_VARIANT (pipeline 442) name no shard.
        gitea = FakeGitea(
            {
                "pipeline-442-r0-30": bundle(
                    {report_member("domains-shared", "mutation.json"): json.dumps(REPORT).encode()}
                ),
                "pipeline-442-r0-20": bundle(
                    {report_member("rest", "mutation.json"): json.dumps(REPORT).encode()}
                ),
            }
        )
        version, _ = self.fetch(gitea)
        self.assertEqual(version, "pipeline-442-r0-20")

    def test_no_baseline_when_nothing_matches(self) -> None:
        gitea = FakeGitea({"pipeline-12-r0-features-core-30": bundle({})})
        self.assertEqual(self.fetch(gitea), (None, None))
        self.assertEqual(gitea.downloads, [])

    def test_downloads_are_bounded(self) -> None:
        empty = bundle({})
        gitea = FakeGitea({f"pipeline-{n}-r0-rest-{n}": empty for n in range(20, 0, -1)})
        self.assertEqual(self.fetch(gitea), (None, None))
        self.assertEqual(len(gitea.downloads), fetch_baseline.MAX_DOWNLOADS)

    def test_rejects_a_member_that_is_not_a_report(self) -> None:
        gitea = FakeGitea({"pipeline-1-r0-rest-1": bundle({report_member("rest"): b"[]"})})
        with self.assertRaisesRegex(fetch_baseline.GiteaError, "not a mutation testing report"):
            self.fetch(gitea)

    def test_main_never_fails_the_step(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            destination = str(Path(directory) / "incremental.json")
            with patch.dict("os.environ", {}, clear=True), patch("builtins.print") as said:
                self.assertEqual(fetch_baseline.main(["rest", destination]), 0)
            self.assertIn("GITEA_DOWNLOAD_TOKEN is missing", said.call_args.args[0])
            with (
                patch.dict("os.environ", {"GITEA_DOWNLOAD_TOKEN": "credential"}),
                patch.object(
                    fetch_baseline, "fetch", side_effect=fetch_baseline.GiteaError("HTTP 401")
                ),
                patch("builtins.print") as said,
            ):
                self.assertEqual(fetch_baseline.main(["rest", destination]), 0)
            self.assertIn("HTTP 401", said.call_args.args[0])

    def test_main_rejects_a_bad_shard_name(self) -> None:
        with patch("builtins.print"):
            self.assertEqual(fetch_baseline.main(["../etc", "out.json"]), 2)


class VersionNameTests(unittest.TestCase):
    def test_variant_is_part_of_the_version(self) -> None:
        self.assertEqual(
            upload_gitea.version_name("442", "0", "domains-shared", 7),
            "pipeline-442-r0-domains-shared-7",
        )
        self.assertEqual(upload_gitea.version_name("442", "1", "", 7), "pipeline-442-r1-7")

    def test_fetch_finds_what_upload_names(self) -> None:
        for variant in ("rest", "features-core", ""):
            name = upload_gitea.version_name("5", "0", variant, 123)
            match = fetch_baseline.VERSION.fullmatch(name)
            self.assertIsNotNone(match)
            self.assertEqual(match.group("variant") if match else None, variant or None)

    def test_invalid_variants_are_rejected(self) -> None:
        for variant in ("Rest", "-rest", "a/b", "rest shard", "1abc"):
            with self.subTest(variant=variant), self.assertRaisesRegex(ValueError, "VARIANT"):
                upload_gitea.version_name("1", "0", variant, 1)


if __name__ == "__main__":
    unittest.main()
