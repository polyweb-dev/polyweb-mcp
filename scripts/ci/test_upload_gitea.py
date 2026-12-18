"""Isolated checks for archive safety, private HTTPS, and failure handling."""

from __future__ import annotations

import http.server
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import upload_gitea as uploader
import yaml

SCRIPT_DIR = Path(__file__).resolve().parent
REPO = SCRIPT_DIR.parent.parent
# The only workflows with a fetch-baseline step, and the one script it may run there.
BASELINE_FETCHERS = {
    "ui-mutation": "fetch_baseline.py",
    "api-mutation": "fetch_mutmut_baseline.py",
    "code-quality-crap": "fetch_crap_coverage.py",
}
# Heavy or paid workflows must remain strictly manual-only (never triggered on main push).
MANUAL_ONLY_WORKFLOWS = {"api-live", "api-mutation", "ui-mutation"}


class _FakeGiteaResponse:
    def __init__(self, status: int, total: str | None = None, body: bytes = b"") -> None:
        self.status = status
        self._total = total
        self._body = body
        self.will_close = False

    def getheader(self, name: str) -> str | None:
        return self._total if name == "X-Total-Count" else None

    def read(self, _limit: int = -1) -> bytes:
        return self._body

    def close(self) -> None:
        pass


class _FakeGiteaConnection:
    def __init__(
        self,
        pages: list[tuple[int, str | None, bytes]],
        delete_statuses: list[int],
        get_paths: list[str],
        delete_paths: list[str],
    ) -> None:
        self._pages = pages
        self._delete_statuses = delete_statuses
        self._get_paths = get_paths
        self._delete_paths = delete_paths
        self._next: _FakeGiteaResponse | None = None

    def request(self, method: str, path: str, **_kwargs: object) -> None:
        if method == "GET":
            self._get_paths.append(path)
            status, total, body = self._pages.pop(0)
            self._next = _FakeGiteaResponse(status, total, body)
        elif method == "DELETE":
            self._delete_paths.append(path)
            self._next = _FakeGiteaResponse(self._delete_statuses.pop(0))

    def getresponse(self) -> _FakeGiteaResponse:
        assert self._next is not None
        return self._next


class ArtifactTests(unittest.TestCase):
    def symlink_or_skip(
        self,
        link: Path,
        target: Path,
        *,
        target_is_directory: bool = False,
    ) -> None:
        try:
            link.symlink_to(target, target_is_directory=target_is_directory)
        except OSError as exc:
            self.skipTest(f"symlink creation unavailable: {exc}")

    def test_reports_and_log_only_with_selected_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "test_reports/mutation").mkdir(parents=True)
            (root / "mutants/src").mkdir(parents=True)
            (root / "test_reports/.private").mkdir()
            for name in [
                "test_reports/mutation/summary.md",
                "test_reports/mutation/summary.json",
                "mutants/src/copy.json",
                "test_reports/latency.md",
                "mutation-tests.log",
                ".env",
                "test_reports/.env",
                "test_reports/credentials.db",
                "test_reports/.private/token.json",
            ]:
                (root / name).write_text("example")
            self.symlink_or_skip(root / "test_reports/link.txt", root / ".env")
            with patch.dict(os.environ, {"CI_PIPELINE_STATUS": "failure", "SECRET": "hidden"}):
                uploader.make_bundle(root, "api-mutation", root / "bundle.zip")
            with zipfile.ZipFile(root / "bundle.zip") as archive:
                self.assertEqual(
                    set(archive.namelist()),
                    {
                        "ci-metadata.json",
                        "test_reports/mutation/summary.md",
                        "test_reports/mutation/summary.json",
                        "test_reports/latency.md",
                        "mutation-tests.log",
                    },
                )
                metadata = json.loads(archive.read("ci-metadata.json"))
                self.assertEqual(metadata["CI_PIPELINE_STATUS"], "failure")
                self.assertNotIn("SECRET", metadata)

    def test_symlink_report_parent_does_not_escape_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "outside/backend").mkdir(parents=True)
            (root / "outside/backend/secret.json").write_text("secret")
            self.symlink_or_skip(root / "coverage", root / "outside", target_is_directory=True)
            self.assertEqual(uploader.report_files(root, "api-mutation"), [])

    def test_ui_reports_include_playwright_output_and_exclude_test_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in [
                "polyweb-ui/playwright-report/index.html",
                "polyweb-ui/test-results/results.json",
                "polyweb-ui/test-results/video.webm",
                "polyweb-ui/coverage/index.html",
                "polyweb-ui/coverage/lcov.info",
                "polyweb-ui/test-results/debug.info",
            ]:
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text("example")
            files = uploader.report_files(root, "ui-bdd")
            self.assertEqual(
                {path.relative_to(root).as_posix() for path in files},
                {
                    "polyweb-ui/coverage/index.html",
                    "polyweb-ui/coverage/lcov.info",
                    "polyweb-ui/playwright-report/index.html",
                    "polyweb-ui/test-results/results.json",
                },
            )

    def test_tree_hashes_fingerprints_repo_and_handles_non_git_dirs(self) -> None:
        hashes = uploader.tree_hashes(REPO)
        self.assertEqual(set(hashes), {"ui", "backend", "provider_mock"})
        for value in hashes.values():
            self.assertRegex(value, r"^[0-9a-f]{64}$")
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(uploader.tree_hashes(Path(directory)), {})

    def test_size_and_file_count_limits(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "unit-tests.log").write_text("12345")
            with (
                patch.object(uploader, "MAX_BYTES", 4),
                self.assertRaisesRegex(ValueError, r"MiB limit.*unit-tests\.log"),
            ):
                uploader.report_files(root, "api-unit")
            with (
                patch.object(uploader, "MAX_FILES", 0),
                self.assertRaisesRegex(ValueError, r"0-file limit.*unit-tests\.log"),
            ):
                uploader.report_files(root, "api-unit")

    def test_setup_failure_still_produces_metadata_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            uploader.make_bundle(root, "api-unit", root / "bundle.zip")
            with zipfile.ZipFile(root / "bundle.zip") as archive:
                self.assertEqual(archive.namelist(), ["ci-metadata.json"])

    def test_private_tls_upload_and_rejected_redirect(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "bundle.zip"
            archive.write_bytes(b"test ZIP")
            for status in [201, 302, 401, 413, 500]:
                with (
                    patch.object(uploader.socket, "create_connection") as tcp,
                    patch.object(uploader.ssl, "create_default_context") as context,
                    patch.object(uploader.http.client, "HTTPSConnection") as https,
                    patch("builtins.print"),
                ):
                    connection = https.return_value
                    connection.getresponse.return_value.status = status
                    if status == 201:
                        uploader.publish(archive, "package", "version", "credential")
                    else:
                        with self.assertRaisesRegex(RuntimeError, f"HTTP {status}"):
                            uploader.publish(archive, "package", "version", "credential")
                    tcp.assert_called_once_with(("100.64.0.2", 443), timeout=120)
                    context.return_value.wrap_socket.assert_called_once_with(
                        tcp.return_value.__enter__.return_value,
                        server_hostname="gitea.thiocyanate.dev",
                    )
                    call = connection.request.call_args
                    self.assertEqual(
                        call.args[:2],
                        (
                            "PUT",
                            "/api/packages/polyweb/generic/package/version/reports.zip",
                        ),
                    )
                    self.assertEqual(call.kwargs["headers"]["Content-Length"], "8")
                    self.assertEqual(call.kwargs["headers"]["Authorization"], "token credential")
                    connection.close.assert_called_once()

    def test_package_owner_can_be_selected_at_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "bundle.zip"
            archive.write_bytes(b"test ZIP")
            with (
                patch.dict(os.environ, {"GITEA_PACKAGE_OWNER": "existing-owner"}),
                patch.object(uploader.socket, "create_connection"),
                patch.object(uploader.ssl, "create_default_context"),
                patch.object(uploader.http.client, "HTTPSConnection") as https,
                patch("builtins.print"),
            ):
                https.return_value.getresponse.return_value.status = 201
                uploader.publish(archive, "polyweb-api-unit", "version", "credential")
                request = https.return_value.request.call_args
                self.assertEqual(
                    request.args[1],
                    "/api/packages/existing-owner/generic/polyweb-api-unit/version/reports.zip",
                )

    def test_missing_token_stops_before_archive_or_connection(self) -> None:
        with (
            patch.dict(os.environ, {}, clear=True),
            patch("sys.argv", ["upload_gitea.py", "api-unit"]),
            patch.object(uploader, "publish") as publish,
        ):
            with self.assertRaisesRegex(ValueError, "missing"):
                uploader.main()
            publish.assert_not_called()

    def test_prune_package_deletes_oldest_ci_versions_and_skips_non_ci(self) -> None:
        pages = [
            (
                200,
                "5",
                json.dumps(
                    [
                        {"version": "pipeline-104-r0-400"},
                        {"version": "manual-release-v1"},
                        {"version": "pipeline-103-r0-300"},
                        {"version": "pipeline-102-r0-200"},
                    ]
                ).encode(),
            ),
            (
                200,
                "5",
                json.dumps(
                    [
                        {"version": "pipeline-102-r0-200"},
                        {"version": "pipeline-101-r0-100"},
                    ]
                ).encode(),
            ),
        ]
        get_paths: list[str] = []
        deleted_paths: list[str] = []
        delete_statuses = [204, 404]

        @uploader.contextlib.contextmanager
        def fake_conn(_timeout: float = 120):
            yield _FakeGiteaConnection(pages, delete_statuses, get_paths, deleted_paths)

        with (
            patch.object(uploader, "LIST_PAGE_SIZE", 4),
            patch.object(uploader, "gitea_connection", fake_conn),
            patch("builtins.print"),
        ):
            count = uploader.prune_package("polyweb-api-unit", keep=2, token="tok")
        self.assertEqual(count, 1)
        self.assertEqual(
            deleted_paths,
            [
                "/api/v1/packages/polyweb/generic/polyweb-api-unit/pipeline-101-r0-100",
                "/api/v1/packages/polyweb/generic/polyweb-api-unit/pipeline-102-r0-200",
            ],
        )

    def test_list_package_versions_short_circuits_when_within_keep(self) -> None:
        get_paths: list[str] = []
        pages = [(200, "12", b"[]")]

        @uploader.contextlib.contextmanager
        def fake_conn(_timeout: float = 120):
            yield _FakeGiteaConnection(pages, [], get_paths, [])

        with patch.object(uploader, "gitea_connection", fake_conn):
            self.assertEqual(
                uploader.list_package_versions("polyweb", "polyweb-api-unit", "tok", keep=79),
                [],
            )
        self.assertEqual(len(get_paths), 1)

    def test_publish_with_retention_sweeps_all_workflows_on_403(self) -> None:
        archive = Path("bundle.zip")
        prune_calls: list[tuple[str, int]] = []
        publish_attempts = 0

        def fake_prune(package: str, keep: int, _token: str) -> int:
            prune_calls.append((package, keep))
            return 10 if package == "polyweb-api-unit" else 0

        def fake_publish(_archive: Path, _package: str, _version: str, _token: str) -> None:
            nonlocal publish_attempts
            publish_attempts += 1
            if publish_attempts == 1:
                raise uploader.GiteaHttpError("upload", 403)

        with (
            patch.object(uploader, "prune_package", side_effect=fake_prune),
            patch.object(uploader, "publish", side_effect=fake_publish),
        ):
            uploader.publish_with_retention(archive, "api-live", "pipeline-1-r0-1", "tok", keep=80)

        self.assertEqual(publish_attempts, 2)
        self.assertEqual(prune_calls[0], ("polyweb-api-live", 79))
        self.assertIn(("polyweb-api-unit", 80), prune_calls[1:])

        with (
            patch.object(uploader, "prune_package", return_value=0),
            patch.object(
                uploader, "publish", side_effect=uploader.GiteaHttpError("upload", 403)
            ) as failing_publish,
        ):
            with self.assertRaisesRegex(RuntimeError, "HTTP 403"):
                uploader.publish_with_retention(archive, "api-live", "pipeline-1-r0-1", "tok")
            self.assertEqual(failing_publish.call_count, 1)

    def test_all_manual_workflows_upload_after_failure_without_test_secrets(self) -> None:
        for workflow, log in uploader.WORKFLOWS.items():
            with self.subTest(workflow=workflow):
                config = yaml.safe_load((REPO / ".woodpecker" / f"{workflow}.yaml").read_text())
                when = config["when"]
                self.assertEqual(when[0], {"event": "manual"})
                if workflow in MANUAL_ONLY_WORKFLOWS:
                    self.assertEqual(when, [{"event": "manual"}])
                else:
                    self.assertEqual(len(when), 2)
                    push_trigger = when[1]
                    self.assertEqual(push_trigger.get("event"), "push")
                    self.assertEqual(push_trigger.get("branch"), "main")
                    self.assertLessEqual(set(push_trigger), {"event", "branch", "path"})
                    self.assertTrue(push_trigger.get("path", {}).get("include"))
                steps = config["steps"]
                *run_steps, upload = list(steps.items())
                upload = upload[1]
                self.assertTrue(run_steps)
                all_commands = []
                for name, step in run_steps:
                    secrets = [
                        value
                        for value in (step.get("environment") or {}).values()
                        if isinstance(value, dict) and "from_secret" in value
                    ]
                    if name == "fetch-baseline":
                        # The one secret-holding step before the tests: it runs only
                        # its workflow's fetch script, never test code, in its own
                        # container.
                        self.assertEqual(name, run_steps[0][0])
                        commands = "\n".join(step["commands"])
                        self.assertIn(f"python scripts/ci/{BASELINE_FETCHERS[workflow]}", commands)
                        self.assertNotIn("run-and-log.sh", commands)
                    else:
                        self.assertEqual(secrets, [], f"{workflow} step {name} holds a secret")
                    self.assertNotIn("failure", step)
                    all_commands.extend(step["commands"])
                self.assertIn(f"run-and-log.sh {log}", "\n".join(all_commands))
                for command in all_commands:
                    if " -c '" in command:
                        # Pipeline 436: an apostrophe in a comment ended the quoted
                        # script early, and the rest ran outside it. Only the
                        # closing quote may remain once '\'' escapes are removed.
                        body = command.split(" -c '", 1)[1].replace("'\\''", "")
                        self.assertEqual(body.count("'"), 1, f"stray ' in {workflow}")
                expected_upload_events = (
                    "manual" if workflow in MANUAL_ONLY_WORKFLOWS else ["manual", "push"]
                )
                self.assertEqual(
                    upload["when"],
                    [
                        {"event": expected_upload_events, "status": ["success", "failure"]},
                    ],
                )
                self.assertEqual(
                    upload["environment"]["GITEA_UPLOAD_TOKEN"],
                    {
                        "from_secret": "gitea_artifact_upload_token",
                    },
                )
                self.assertIn("@sha256:", upload["image"])
                self.assertEqual(
                    upload["commands"], [f"python scripts/ci/upload_gitea.py {workflow}"]
                )

    def test_log_wrapper_preserves_failure_and_progress(self) -> None:
        if shutil.which("stdbuf") is None:
            self.skipTest("GNU stdbuf is not available")
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "command.log"
            clean_env = {
                key: value
                for key, value in os.environ.items()
                if key not in {"CI", "CI_MACHINE", "CI_GCP_METADATA_ADDRESS"}
            }
            result = subprocess.run(
                [
                    "bash",
                    str(SCRIPT_DIR / "run-and-log.sh"),
                    str(log),
                    "bash",
                    "-c",
                    "printf 'first\\rsecond\\n'; exit 7",
                ],
                capture_output=True,
                check=False,
                env={**clean_env, "CI_METRICS_DIR": str(Path(directory) / "metrics")},
            )
            self.assertEqual(result.returncode, 7)
            self.assertEqual(result.stdout, b"first\nsecond\n")
            self.assertEqual(log.read_bytes(), b"first\rsecond\n")
            metrics = json.loads((Path(directory) / "metrics" / "command.json").read_text())
            self.assertEqual(metrics["exit_status"], 7)
            self.assertFalse(metrics["timed_out"])
            self.assertEqual(metrics["limit_seconds"], 3300)

    def run_wrapper(
        self, directory: str, command: str, **env: str
    ) -> subprocess.CompletedProcess[bytes]:
        base_env = {
            key: value
            for key, value in os.environ.items()
            if key not in {"CI", "CI_MACHINE", "CI_GCP_METADATA_ADDRESS"}
        }
        return subprocess.run(
            [
                "bash",
                str(SCRIPT_DIR / "run-and-log.sh"),
                str(Path(directory) / "step.log"),
                *("bash", "-c", command),
            ],
            capture_output=True,
            check=False,
            env={**base_env, "CI_METRICS_DIR": str(Path(directory) / "metrics"), **env},
        )

    def test_log_wrapper_stops_a_stalled_step_with_a_clear_time_limit_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            result = self.run_wrapper(
                directory, "echo started; sleep 30", CI_STEP_TIMEOUT_SECONDS="1"
            )
            self.assertEqual(result.returncode, 124)
            self.assertIn(b"CI_TIME_LIMIT_EXCEEDED", result.stderr)
            self.assertIn(b"longer than 60 minutes", result.stderr)
            log = (Path(directory) / "step.log").read_text()
            self.assertTrue(log.startswith("started\n"))
            self.assertIn("CI_TIME_LIMIT_EXCEEDED", log)
            metrics = json.loads((Path(directory) / "metrics" / "step.json").read_text())
            self.assertTrue(metrics["timed_out"])

    def test_log_wrapper_never_raises_the_step_limit_past_the_fixed_cap(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            result = self.run_wrapper(directory, "true", CI_STEP_TIMEOUT_SECONDS="86400")
            self.assertEqual(result.returncode, 0)
            self.assertIn(b"exceeds the fixed cap", result.stderr)
            metrics = json.loads((Path(directory) / "metrics" / "step.json").read_text())
            self.assertEqual(metrics["limit_seconds"], 3300)

    def test_log_wrapper_shortens_the_limit_to_the_worker_vm_deadline(self) -> None:
        # /proc/uptime of a long-running host is far past any VM lifetime.
        with tempfile.TemporaryDirectory() as directory:
            result = self.run_wrapper(directory, "true", CI_MACHINE="gcp-spot-standard-1")
            self.assertEqual(result.returncode, 0)
            metrics = json.loads((Path(directory) / "metrics" / "step.json").read_text())
            self.assertLessEqual(metrics["limit_seconds"], 3300)

    def run_on_metadata_server(
        self, directory: str, command: str, lifetime: bytes | None, **env: str
    ) -> subprocess.CompletedProcess[bytes]:
        """Run the wrapper as on a GCP worker, against a fake metadata server."""

        class Metadata(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.headers.get("Metadata-Flavor") != "Google":
                    status, body = 403, b"forbidden"
                elif self.path.endswith("/attributes/ci-lifetime-minutes"):
                    status, body = (200, lifetime) if lifetime else (404, b"<html>404</html>")
                elif self.path.endswith("/machine-type"):
                    status, body = 200, b"projects/1/machineTypes/n2-highcpu-64"
                elif self.path.endswith("/zone"):
                    status, body = 200, b"projects/1/zones/northamerica-northeast2-a"
                else:
                    status, body = 200, b"gcp-spot-mutation-123"
                self.send_response(status)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: object) -> None:
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Metadata)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        return self.run_wrapper(
            directory,
            command,
            **{
                "CI": "woodpecker",
                "CI_MACHINE": "",
                "CI_GCP_METADATA_ADDRESS": f"127.0.0.1/{server.server_port}",
                **env,
            },
        )

    def assert_vm_limit(self, metrics: dict[str, object], lifetime_min: int) -> None:
        step_cap = lifetime_min * 60 - 300
        uptime = Path("/proc/uptime")
        if uptime.is_file():
            uptime_s = int(uptime.read_text().split(".")[0])
            vm_left = lifetime_min * 60 - uptime_s - 120
            expected = max(60, min(step_cap, vm_left))
            self.assertLessEqual(abs(int(metrics["limit_seconds"]) - expected), 2)
        else:
            self.assertLessEqual(int(metrics["limit_seconds"]), step_cap)

    def test_log_wrapper_finds_the_worker_vm_through_gcp_metadata(self) -> None:
        # Woodpecker leaves CI_MACHINE empty; the wrapper asks the metadata server.
        # A VM without the lifetime key (created before it existed) lives 60 minutes.
        with tempfile.TemporaryDirectory() as directory:
            result = self.run_on_metadata_server(directory, "true", None)
            self.assertEqual(result.returncode, 0)
            metrics = json.loads((Path(directory) / "metrics" / "step.json").read_text())
            self.assertEqual(metrics["machine"], "gcp-spot-mutation-123")
            self.assertEqual(metrics["machine_type"], "n2-highcpu-64")
            self.assertEqual(metrics["zone"], "northamerica-northeast2-a")
            self.assertEqual(metrics["job_limit_minutes"], 60)
            self.assert_vm_limit(metrics, 60)

    def test_log_wrapper_takes_the_job_limit_from_the_vm_lifetime(self) -> None:
        # worker.py writes the profile's lifetime (120 minutes for mutation) to metadata.
        with tempfile.TemporaryDirectory() as directory:
            result = self.run_on_metadata_server(
                directory, "true", b"120", CI_STEP_TIMEOUT_SECONDS="6900"
            )
            self.assertEqual(result.returncode, 0)
            self.assertNotIn(b"exceeds the fixed cap", result.stderr)
            metrics = json.loads((Path(directory) / "metrics" / "step.json").read_text())
            self.assertEqual(metrics["job_limit_minutes"], 120)
            self.assert_vm_limit(metrics, 120)

    def test_log_wrapper_reads_the_vm_lifetime_when_woodpecker_names_the_machine(self) -> None:
        # Woodpecker sets CI_MACHINE when the step runs (pipeline 443's step had the VM
        # name, an empty machine type and the 60-minute default on a 120-minute VM).
        with tempfile.TemporaryDirectory() as directory:
            result = self.run_on_metadata_server(
                directory, "true", b"120", CI_MACHINE="gcp-spot-mutation-123"
            )
            self.assertEqual(result.returncode, 0)
            metrics = json.loads((Path(directory) / "metrics" / "step.json").read_text())
            self.assertEqual(metrics["machine"], "gcp-spot-mutation-123")
            self.assertEqual(metrics["machine_type"], "n2-highcpu-64")
            self.assertEqual(metrics["job_limit_minutes"], 120)
            self.assert_vm_limit(metrics, 120)

    def test_log_wrapper_ignores_an_invalid_vm_lifetime(self) -> None:
        for lifetime in (b"0", b"121", b"9999", b"abc"):
            with self.subTest(lifetime=lifetime), tempfile.TemporaryDirectory() as directory:
                result = self.run_on_metadata_server(directory, "true", lifetime)
                self.assertEqual(result.returncode, 0)
                metrics = json.loads((Path(directory) / "metrics" / "step.json").read_text())
                self.assertEqual(metrics["job_limit_minutes"], 60)

    def test_log_wrapper_metrics_failure_never_changes_the_exit_status(self) -> None:
        # Debian's mawk printed a large io.stat sum as 2.4761e+09, which bash
        # arithmetic rejected and which once failed a passing step.
        real_awk = shutil.which("awk")
        if real_awk is None:
            self.skipTest("awk is not available")
        with tempfile.TemporaryDirectory() as directory:
            stub = Path(directory) / "bin"
            stub.mkdir()
            (stub / "awk").write_text(
                "#!/usr/bin/env bash\n"
                'case "$*" in *sum*) echo 2.4761e+09; exit 0 ;; esac\n'
                f'exec {real_awk} "$@"\n'
            )
            (stub / "awk").chmod(0o755)
            for command, expected in (("true", 0), ("exit 5", 5)):
                with self.subTest(command=command):
                    result = self.run_wrapper(
                        directory, command, PATH=f"{stub}:{os.environ['PATH']}"
                    )
                    self.assertEqual(result.returncode, expected)

    def test_log_wrapper_metrics_can_be_turned_off(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            result = self.run_wrapper(directory, "true", CI_JOB_METRICS="0")
            self.assertEqual(result.returncode, 0)
            self.assertEqual(result.stderr, b"")
            self.assertFalse((Path(directory) / "metrics").exists())


if __name__ == "__main__":
    unittest.main()
