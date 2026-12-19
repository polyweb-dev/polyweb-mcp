"""Coverage reuse selection for incremental code-quality-crap runs, against a fake Gitea."""

from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import fetch_baseline
import fetch_crap_coverage as fetcher

VALID_LCOV = b"TN:\nSF:src/example.ts\nDA:1,1\nend_of_record\n"


def _sqlite_bytes() -> bytes:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "coverage.sqlite"
        conn = sqlite3.connect(path)
        try:
            conn.execute("CREATE TABLE coverage_schema (version INTEGER)")
            conn.execute("CREATE TABLE meta (key TEXT, value TEXT)")
            conn.execute("CREATE TABLE file (id INTEGER PRIMARY KEY, path TEXT)")
            conn.commit()
        finally:
            conn.close()
        return path.read_bytes()


VALID_SQLITE = _sqlite_bytes()


def make_bundle(
    sha: str,
    members: dict[str, bytes],
    *,
    status: str = "success",
    branch: str = "feat",
    tree_hashes: dict[str, str] | None = None,
) -> bytes:
    meta: dict[str, object] = {
        "CI_COMMIT_SHA": sha,
        "CI_COMMIT_BRANCH": branch,
        "CI_PIPELINE_STATUS": status,
    }
    if tree_hashes is not None:
        meta["tree_hashes"] = tree_hashes
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("ci-metadata.json", json.dumps(meta).encode("utf-8"))
        for name, content in members.items():
            archive.writestr(name, content)
    return buffer.getvalue()


class FakeGitea:
    def __init__(self, packages: dict[str, dict[str, bytes]]) -> None:
        self.packages = packages
        self.downloads: list[tuple[str, str]] = []

    def get(self, path: str, token: str) -> bytes:
        assert token == "credential"
        if path.startswith("/api/v1/packages/polyweb/generic/"):
            package = path.removeprefix("/api/v1/packages/polyweb/generic/").split("?", 1)[0]
            if package not in self.packages:
                raise fetch_baseline.GiteaError(f"HTTP 404 for {package}")
            return json.dumps([{"version": name} for name in self.packages[package]]).encode()
        rest = path.removeprefix("/api/packages/polyweb/generic/").removesuffix("/reports.zip")
        package, version = rest.split("/", 1)
        self.downloads.append((package, version))
        return self.packages[package][version]


class FetchCrapCoverageTests(unittest.TestCase):
    def test_parse_scopes_and_shell_scope_cli(self) -> None:
        self.assertEqual(fetcher.parse_scopes(""), ("backend", "ui", "provider-mock"))
        self.assertEqual(fetcher.parse_scopes(" UI , backend "), ("backend", "ui"))
        with self.assertRaisesRegex(ValueError, "Invalid CRAP_SCOPE"):
            fetcher.parse_scopes("backend,bogus")
        with (
            patch.dict("os.environ", {"CRAP_SCOPE": "backend,ui"}, clear=True),
            patch("builtins.print"),
        ):
            self.assertEqual(fetcher.main(["--shell-scope"]), 0)
        with patch.dict("os.environ", {"CRAP_SCOPE": "bogus"}, clear=True):
            self.assertEqual(fetcher.main(["--shell-scope"]), 2)

    def test_reuses_same_commit_artifacts_across_all_four_suites(self) -> None:
        sha = "abc12345"
        gitea = FakeGitea(
            {
                "polyweb-api-unit": {
                    "pipeline-100-r0-1": make_bundle(
                        sha, {"coverage/backend/unit/coverage.sqlite": VALID_SQLITE}
                    )
                },
                "polyweb-api-integration": {
                    "pipeline-101-r0-1": make_bundle(
                        sha, {"coverage/backend/integration/coverage.sqlite": VALID_SQLITE}
                    )
                },
                "polyweb-ui-quality": {
                    "pipeline-102-r0-1": make_bundle(
                        sha, {"polyweb-ui/coverage/lcov.info": VALID_LCOV}
                    )
                },
                "polyweb-provider-mock": {
                    "pipeline-103-r0-1": make_bundle(
                        sha, {"coverage/backend/provider-mock/coverage.lcov": VALID_LCOV}
                    )
                },
            }
        )
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(fetcher.upload_gitea, "tree_hashes", return_value={}),
        ):
            root = Path(directory)
            record = fetcher.restore(root, "credential", sha, "all", False, gitea.get)
            for name in ("backend_unit", "backend_integration", "ui", "provider_mock"):
                self.assertEqual(record["suites"][name]["match"], "commit")
            self.assertEqual(
                (root / "coverage/backend/unit/coverage.sqlite").read_bytes(), VALID_SQLITE
            )
            self.assertEqual(
                (root / "coverage/backend/integration/coverage.sqlite").read_bytes(), VALID_SQLITE
            )
            self.assertEqual((root / "polyweb-ui/coverage/lcov.info").read_bytes(), VALID_LCOV)
            self.assertEqual(
                (root / "polyweb-provider-mock/coverage/lcov.info").read_bytes(), VALID_LCOV
            )

    def test_cross_commit_tree_hash_reuse_downloads_shared_crap_bundle_once(self) -> None:
        hashes = {"ui": "ui-hash", "backend": "be-hash", "provider_mock": "pm-hash"}
        bundle = make_bundle(
            "old-sha",
            {
                "coverage/backend/unit/coverage.sqlite": VALID_SQLITE,
                "coverage/backend/integration/coverage.sqlite": VALID_SQLITE,
                "polyweb-ui/coverage/lcov.info": VALID_LCOV,
                "coverage/backend/provider-mock/coverage.lcov": VALID_LCOV,
                "test_reports/crap/summary.txt": b"Failed stages: backend-crap\n",
                "test_reports/ci-metrics/ui-coverage.json": b'{"exit_status": 0}\n',
            },
            status="failure",
            branch="main",
            tree_hashes=hashes,
        )
        gitea = FakeGitea({"polyweb-code-quality-crap": {"pipeline-90-r0-1": bundle}})
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(fetcher.upload_gitea, "tree_hashes", return_value=hashes),
        ):
            record = fetcher.restore(
                Path(directory), "credential", "new-sha", "all", False, gitea.get
            )
            for name in ("backend_unit", "backend_integration", "ui", "provider_mock"):
                self.assertEqual(record["suites"][name]["match"], "tree_hash")
            self.assertEqual(gitea.downloads, [("polyweb-code-quality-crap", "pipeline-90-r0-1")])

    def test_suite_health_and_payload_validation_guards(self) -> None:
        sha = "def67890"
        gitea = FakeGitea(
            {
                "polyweb-api-unit": {
                    "pipeline-202-r0-1": make_bundle(
                        sha, {"coverage/backend/unit/coverage.sqlite": b"not sqlite"}
                    ),
                    "pipeline-201-r0-1": make_bundle(
                        sha,
                        {
                            "coverage/backend/unit/coverage.sqlite": VALID_SQLITE,
                            "test_reports/lint/summary.txt": b"Failed checks: pytest\n",
                        },
                        status="failure",
                    ),
                    "pipeline-200-r0-1": make_bundle(
                        sha,
                        {
                            "coverage/backend/unit/coverage.sqlite": VALID_SQLITE,
                            "test_reports/lint/summary.txt": b"Failed checks: ruff-check\n",
                        },
                        status="failure",
                    ),
                },
                "polyweb-api-integration": {
                    "pipeline-203-r0-1": make_bundle(
                        sha,
                        {"coverage/backend/integration/coverage.sqlite": VALID_SQLITE},
                        status="failure",
                    )
                },
                "polyweb-ui-quality": {
                    "pipeline-205-r0-1": make_bundle(
                        sha, {"polyweb-ui/coverage/lcov.info": b"garbage"}
                    ),
                    "pipeline-204-r0-1": make_bundle(
                        sha,
                        {
                            "polyweb-ui/coverage/lcov.info": VALID_LCOV,
                            "test_reports/lint/ui-summary.txt": b"Failed checks: knip\n",
                        },
                        status="failure",
                    ),
                },
                "polyweb-code-quality-crap": {
                    "pipeline-199-r0-1": make_bundle(
                        sha,
                        {
                            "polyweb-ui/coverage/lcov.info": VALID_LCOV,
                            "coverage/backend/integration/coverage.sqlite": VALID_SQLITE,
                            "test_reports/crap/summary.txt": b"Failed stages: integration-tests\n",
                            "test_reports/ci-metrics/ui-coverage.json": b'{"exit_status": 1}\n',
                        },
                        status="failure",
                    )
                },
            }
        )
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(fetcher.upload_gitea, "tree_hashes", return_value={}),
        ):
            root = Path(directory)
            record = fetcher.restore(root, "credential", sha, "backend,ui", False, gitea.get)
            self.assertEqual(record["suites"]["backend_unit"]["version"], "pipeline-200-r0-1")
            self.assertFalse(record["suites"]["backend_integration"]["reused"])
            self.assertEqual(record["suites"]["ui"]["version"], "pipeline-204-r0-1")
            self.assertTrue(record["suites"]["provider_mock"]["skipped"])

    def test_crap_full_and_missing_token_write_provenance_without_failing(self) -> None:
        gitea = FakeGitea({})
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(fetcher.upload_gitea, "tree_hashes", return_value={}),
        ):
            root = Path(directory)
            record = fetcher.restore(root, "credential", "abc", "backend", True, gitea.get)
            self.assertEqual(record["suites"]["backend_unit"]["reason"], "CRAP_FULL=true")
            self.assertEqual(gitea.downloads, [])
            with (
                patch("pathlib.Path.cwd", return_value=root),
                patch.dict(
                    "os.environ", {"CI_COMMIT_SHA": "abc", "CRAP_SCOPE": "backend"}, clear=True
                ),
                patch("builtins.print"),
            ):
                self.assertEqual(fetcher.main([]), 0)
            written = json.loads((root / fetcher.SOURCES_PATH).read_text())
            self.assertEqual(
                written["suites"]["backend_unit"]["reason"], "GITEA_DOWNLOAD_TOKEN is missing"
            )
            self.assertTrue(written["suites"]["ui"]["skipped"])

    def test_range_reader_fetches_metadata_without_downloading_large_unmatched_payload(
        self,
    ) -> None:
        blob = make_bundle("sha-1", {"big.bin": b"X" * 100_000})
        requests: list[tuple[str, dict[str, str] | None]] = []

        class _FakeClient:
            def request(
                self, method: str, path: str, headers: dict[str, str] | None = None
            ) -> tuple[int, dict[str, str], bytes]:
                requests.append((method, headers))
                if method == "HEAD":
                    return 200, {"content-length": str(len(blob))}, b""
                if headers and "Range" in headers:
                    start, end = (
                        int(x) for x in headers["Range"].removeprefix("bytes=").split("-")
                    )
                    return 206, {}, blob[start : end + 1]
                return 200, {}, blob

        reader = fetch_baseline.GiteaRangeReader.open(_FakeClient(), "/reports.zip")  # type: ignore[arg-type]
        with zipfile.ZipFile(reader) as zf:
            self.assertIn("big.bin", zf.namelist())
            meta = json.loads(zf.read("ci-metadata.json"))
        self.assertEqual(meta["CI_COMMIT_SHA"], "sha-1")
        total_fetched = sum(
            (
                int(h["Range"].split("-")[1])
                - int(h["Range"].removeprefix("bytes=").split("-")[0])
                + 1
            )
            for m, h in requests
            if m == "GET" and h and "Range" in h
        )
        self.assertLess(total_fetched, len(blob))


if __name__ == "__main__":
    unittest.main()
