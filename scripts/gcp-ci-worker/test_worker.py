"""Isolated checks for generated startup commands. No cloud or Docker access."""

import argparse
import dataclasses
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import worker
import workers_config

# The committed workers.toml: these tests also pin its reviewed values.
SETTINGS = workers_config.load_settings()


def with_candidates(profile, *pairs):
    """SETTINGS with one profile's candidates replaced."""
    profiles = dict(SETTINGS.profiles)
    profiles[profile] = dataclasses.replace(profiles[profile], candidates=tuple(pairs))
    return dataclasses.replace(SETTINGS, profiles=profiles)


class BootstrapTests(unittest.TestCase):
    def test_bootstrap_passes_credentials_as_literal_arguments(self):
        secret = "space ' quote; $(touch /tmp/ci-bootstrap-injection)"
        script = worker.generate_startup_script(
            "ci-test", "test-auth", secret, "provider=gcp,size=standard", 15
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log = root / "calls.jsonl"
            for command in ("systemd-run", "systemctl", "tailscale", "docker"):
                executable = root / command
                executable.write_text(
                    f"#!{sys.executable}\nimport json, os, sys\n"
                    "with open(os.environ['CALL_LOG'], 'a') as f:\n"
                    "    f.write(json.dumps(sys.argv) + '\\n')\n"
                )
                executable.chmod(0o755)
            subprocess.run(
                ["bash", "-s"],
                input=script,
                text=True,
                check=True,
                capture_output=True,
                env={**os.environ, "PATH": f"{root}:/usr/bin:/bin", "CALL_LOG": str(log)},
            )
            calls = [json.loads(line) for line in log.read_text().splitlines()]
        docker_run = next(
            call for call in calls if Path(call[0]).name == "docker" and call[1] == "run"
        )
        self.assertIn("WOODPECKER_AGENT_SECRET=" + secret, docker_run)
        self.assertIn("--pull=never", docker_run)
        self.assertIn("WOODPECKER_MAX_WORKFLOWS=1", docker_run)
        self.assertIn("--on-active=15m", calls[0])
        tailscale = next(call for call in calls if Path(call[0]).name == "tailscale")
        self.assertIn("--authkey=test-auth", tailscale)
        self.assertIn("--timeout=60s", tailscale)
        self.assertFalse(Path("/tmp/ci-bootstrap-injection").exists())

    def test_bootstrap_has_no_package_or_image_downloads(self):
        script = worker.generate_startup_script("ci-test", "auth", "secret", "provider=gcp", 10)
        subprocess.run(["bash", "-n"], input=script, text=True, check=True)
        for command in ("apt-get", "curl ", "docker pull"):
            self.assertNotIn(command, script)
        self.assertIn("WOODPECKER_BACKEND_DOCKER_VOLUMES=", script)

    def test_bootstrap_requires_a_shutdown_deadline(self):
        for lifetime in (0, -1, worker.MAX_LIFETIME_MINUTES + 1):
            with self.assertRaises(ValueError):
                worker.generate_startup_script(
                    "ci-test", "auth", "secret", "provider=gcp", lifetime
                )


class ImageBuildTests(unittest.TestCase):
    def run_builder(self, marker):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log = root / "calls.jsonl"
            executable = root / "gcloud"
            executable.write_text(
                f"#!{sys.executable}\nimport json, os, sys\n"
                "args = sys.argv[1:]\n"
                "with open(os.environ['CALL_LOG'], 'a') as f: f.write(json.dumps(args) + '\\n')\n"
                "if 'instances' in args and 'describe' in args: sys.exit(1)\n"
                "if 'get-serial-port-output' in args: print(os.environ['BAKE_MARKER'])\n"
            )
            executable.chmod(0o755)
            result = subprocess.run(
                ["bash", str(Path(__file__).with_name("build-image.sh")), "test-image"],
                env={
                    **os.environ,
                    "PATH": f"{root}:/usr/bin:/bin",
                    "CALL_LOG": str(log),
                    "BAKE_MARKER": marker,
                },
                capture_output=True,
                text=True,
            )
            calls = [json.loads(line) for line in log.read_text().splitlines()]
        return result, calls

    def test_capture_stops_builder_and_deletes_it(self):
        result, calls = self.run_builder("CI_IMAGE_BAKE_SUCCESS")
        self.assertEqual(result.returncode, 0, result.stderr)
        stop = next(i for i, c in enumerate(calls) if "stop" in c)
        capture = next(i for i, c in enumerate(calls) if "images" in c and "create" in c)
        self.assertLess(stop, capture)
        self.assertIn("delete", calls[-1])
        self.assertIn("--delete-disks=all", calls[-1])

    def test_builder_disk_is_small_because_it_sets_the_worker_minimum(self):
        # A worker boot disk cannot be smaller than its image (POLYWEBMCP-69).
        _, calls = self.run_builder("CI_IMAGE_BAKE_SUCCESS")
        create = next(c for c in calls if "instances" in c and "create" in c)
        self.assertIn("--boot-disk-size=30GB", create)
        capture = next(c for c in calls if "images" in c and "create" in c)
        self.assertIn("--family=woodpecker-ci-worker", capture)

    def test_failed_preparation_deletes_builder_without_capture(self):
        result, calls = self.run_builder("CI_IMAGE_BAKE_FAILED")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(any("images" in c and "create" in c for c in calls))
        self.assertIn("delete", calls[-1])


class AllocationTests(unittest.TestCase):
    def zone_result(self):
        return subprocess.CompletedProcess(
            [],
            0,
            stdout=json.dumps(
                [
                    {"name": region + suffix, "region": "regions/" + region}
                    for region in [
                        "asia-south2",
                        "us-west4",
                        "northamerica-northeast2",
                        "europe-west8",
                    ]
                    for suffix in ["-b", "-a"]
                ]
            ),
        )

    def test_standard_pairs_follow_screenshot_order_and_all_zones(self):
        with patch.object(worker, "run_gcloud", return_value=self.zone_result()) as run:
            self.assertEqual(
                worker.worker_candidates(SETTINGS, {}, "standard", None),
                [
                    ("n2-highcpu-16", "northamerica-northeast2-a"),
                    ("n2-highcpu-16", "northamerica-northeast2-b"),
                    ("e2-highcpu-16", "us-west4-a"),
                    ("e2-highcpu-16", "us-west4-b"),
                    ("n2-highcpu-16", "asia-south2-a"),
                    ("n2-highcpu-16", "asia-south2-b"),
                ],
            )
            self.assertIn(f"--project={SETTINGS.project}", run.call_args.args[0])

    def test_mutation_and_combined_use_same_64cpu_preferences(self):
        with patch.object(worker, "run_gcloud", return_value=self.zone_result()):
            for profile in ["mutation", "combined"]:
                with self.subTest(profile=profile):
                    candidates = worker.worker_candidates(SETTINGS, {}, profile, None)
                    self.assertEqual(
                        [zone for _, zone in candidates],
                        [
                            "northamerica-northeast2-a",
                            "northamerica-northeast2-b",
                            "asia-south2-a",
                            "asia-south2-b",
                            "europe-west8-a",
                            "europe-west8-b",
                        ],
                    )
                    self.assertEqual({machine for machine, _ in candidates}, {"n2-highcpu-64"})

    def test_small_and_medium_keep_standard_regions_with_their_own_sizes(self):
        expected_zones = [
            "northamerica-northeast2-a",
            "northamerica-northeast2-b",
            "us-west4-a",
            "us-west4-b",
            "asia-south2-a",
            "asia-south2-b",
        ]
        cases = {
            "small": {"n2-highcpu-4", "e2-highcpu-4"},
            "medium": {"n2-highcpu-8", "e2-highcpu-8"},
        }
        with patch.object(worker, "run_gcloud", return_value=self.zone_result()):
            for profile, machines in cases.items():
                with self.subTest(profile=profile):
                    candidates = worker.worker_candidates(SETTINGS, {}, profile, None)
                    self.assertEqual([zone for _, zone in candidates], expected_zones)
                    self.assertEqual({machine for machine, _ in candidates}, machines)

    def test_explicit_zone_disables_discovery_and_machine_override_is_honored(self):
        with patch.object(worker, "run_gcloud") as run:
            self.assertEqual(
                worker.worker_candidates(SETTINGS, {}, "combined", "custom-a", "custom-64"),
                [("custom-64", "custom-a")],
            )
            run.assert_not_called()

    def test_custom_candidates_and_missing_region(self):
        settings = with_candidates(
            "standard", ("n2-highcpu-16", "missing"), ("e2-highcpu-16", "us-west4")
        )
        with patch.object(worker, "run_gcloud", return_value=self.zone_result()):
            self.assertEqual(
                worker.worker_candidates(settings, {}, "standard", None),
                [("e2-highcpu-16", "us-west4-a"), ("e2-highcpu-16", "us-west4-b")],
            )

    def test_capacity_fallback_changes_machine_and_region_together(self):
        error = subprocess.CalledProcessError(1, "gcloud", stderr="ZONE_RESOURCE_POOL_EXHAUSTED")
        success = subprocess.CompletedProcess([], 0, stdout="created")
        with patch.object(worker, "run_gcloud", side_effect=[error, success]) as run:
            result = worker.create_in_candidates(
                ["--zone=northamerica-northeast2-a", "--machine-type=n2-highcpu-16"],
                {},
                [("n2-highcpu-16", "northamerica-northeast2-a"), ("e2-highcpu-16", "us-west4-a")],
            )
            self.assertIs(result, success)
            self.assertEqual(
                run.call_args.args[0], ["--zone=us-west4-a", "--machine-type=e2-highcpu-16"]
            )

    def test_regional_cpu_quota_skips_region_but_not_other_regions(self):
        error = subprocess.CalledProcessError(
            1,
            "gcloud",
            stderr="Quota 'N2_CPUS' exceeded. Limit: 100.0 in region northamerica-northeast2.",
        )
        for source, target, region in (
            ("n2-highcpu-16", "e2-highcpu-16", "us-west4"),
            ("n2-highcpu-64", "n2-highcpu-64", "asia-south2"),
        ):
            with (
                self.subTest(machine=source),
                patch.object(
                    worker,
                    "run_gcloud",
                    side_effect=[error, subprocess.CompletedProcess([], 0, stdout="ok")],
                ) as run,
            ):
                attempts = []
                worker.create_in_candidates(
                    ["--zone=first", "--machine-type=first"],
                    {},
                    [
                        (source, "northamerica-northeast2-a"),
                        (source, "northamerica-northeast2-b"),
                        (target, f"{region}-a"),
                    ],
                    attempts,
                )
                self.assertEqual(run.call_count, 2)
                self.assertIn(f"--machine-type={target}", run.call_args.args[0])
                self.assertIn(f"--zone={region}-a", run.call_args.args[0])
                self.assertEqual(attempts[0]["reason"], "regional_quota")
                self.assertTrue(attempts[1]["ok"])

    def test_regional_address_and_instance_quotas_skip_region(self):
        # Every worker has an external IP and a region allows 8 by default, so a
        # ninth VM must spill to the next region instead of failing.
        for detail in [
            "Quota 'IN_USE_ADDRESSES' exceeded.  Limit: 8.0 in region northamerica-northeast2.",
            "Quota 'INSTANCES' exceeded.  Limit: 24.0 in region northamerica-northeast2.",
        ]:
            with (
                self.subTest(detail=detail),
                patch.object(
                    worker,
                    "run_gcloud",
                    side_effect=[
                        subprocess.CalledProcessError(1, "gcloud", stderr=detail),
                        subprocess.CompletedProcess([], 0, stdout="ok"),
                    ],
                ) as run,
            ):
                worker.create_in_candidates(
                    ["--zone=first", "--machine-type=first"],
                    {},
                    [
                        ("n2-highcpu-4", "northamerica-northeast2-a"),
                        ("n2-highcpu-4", "northamerica-northeast2-b"),
                        ("e2-highcpu-4", "us-west4-a"),
                    ],
                )
                self.assertEqual(run.call_count, 2)
                self.assertIn("--zone=us-west4-a", run.call_args.args[0])

    def test_fatal_errors_do_not_allocate_in_other_regions(self):
        for detail in [
            "PERMISSION_DENIED",
            "connection timed out",
            "INVALID_FIELD_VALUE",
            "Quota CPUS_ALL_REGIONS exceeded in all regions",
        ]:
            with (
                self.subTest(detail=detail),
                patch.object(
                    worker,
                    "run_gcloud",
                    side_effect=subprocess.CalledProcessError(1, "gcloud", stderr=detail),
                ) as run,
            ):
                with self.assertRaises(subprocess.CalledProcessError):
                    worker.create_in_candidates(
                        ["--zone=a", "--machine-type=n2"],
                        {},
                        [("n2", "first-a"), ("e2", "second-a")],
                    )
                self.assertEqual(run.call_count, 1)

    def test_all_capacity_failures_and_empty_candidates_fail(self):
        error = subprocess.CalledProcessError(1, "gcloud", stderr="ZONE_RESOURCE_POOL_EXHAUSTED")
        with patch.object(worker, "run_gcloud", side_effect=error) as run:
            with self.assertRaises(subprocess.CalledProcessError):
                worker.create_in_candidates(
                    ["--zone=a", "--machine-type=n2"], {}, [("n2", "first-a"), ("e2", "second-a")]
                )
            self.assertEqual(run.call_count, 2)
        with self.assertRaises(ValueError):
            worker.create_in_candidates([], {}, [])

    def test_create_preserves_spot_and_profile_labels(self):
        for profile, machine, labels, lifetime in [
            ("small", "n2-highcpu-4", "size=small,provider=gcp,spot=true", 60),
            ("medium", "n2-highcpu-8", "size=medium,provider=gcp,spot=true", 60),
            ("standard", "n2-highcpu-16", "size=standard,provider=gcp,spot=true", 60),
            ("mutation", "n2-highcpu-64", "size=heavy,provider=gcp,spot=true", 120),
            ("combined", "n2-highcpu-64", "size=*,provider=gcp,spot=true", 60),
        ]:
            args = argparse.Namespace(
                profile=profile,
                project=None,
                zone=None,
                machine_type=None,
                labels=None,
                lifetime=None,
                name="test-worker",
            )
            with (
                patch.object(worker, "get_config", return_value={"WOODPECKER_AGENT_SECRET": "s"}),
                patch.object(worker, "worker_candidates", return_value=[(machine, "first-a")]),
                patch.object(worker, "generate_headscale_key", return_value="auth"),
                patch.object(
                    worker, "generate_startup_script", return_value="#!/bin/bash\n"
                ) as startup,
                patch.object(
                    worker,
                    "create_in_candidates",
                    return_value=subprocess.CompletedProcess([], 0, stdout=""),
                ) as create,
            ):
                self.assertEqual(worker.cmd_create(args), 0)
                self.assertIn("--machine-type=" + machine, create.call_args.args[0])
                self.assertIn("--provisioning-model=SPOT", create.call_args.args[0])
                # GCP itself deletes the VM at the deadline, even if the guest hangs.
                self.assertIn("--instance-termination-action=DELETE", create.call_args.args[0])
                self.assertIn(f"--max-run-duration={lifetime}m", create.call_args.args[0])
                # run-and-log.sh reads the lifetime from the VM's metadata.
                self.assertIn(
                    f"--metadata=ci-lifetime-minutes={lifetime}", create.call_args.args[0]
                )
                self.assertEqual(startup.call_args.kwargs["max_lifetime_min"], lifetime)
                self.assertIn(f"--image-family={SETTINGS.image_family}", create.call_args.args[0])
                self.assertIn(
                    f"--boot-disk-size={SETTINGS.boot_disk_size}", create.call_args.args[0]
                )
                self.assertEqual(startup.call_args.kwargs["agent_labels"], labels)

    def test_create_refuses_a_lifetime_past_the_profile_limit(self):
        for profile, lifetime in (("standard", 61), ("mutation", worker.MAX_LIFETIME_MINUTES + 1)):
            args = argparse.Namespace(
                profile=profile,
                project=None,
                zone=None,
                machine_type=None,
                labels=None,
                lifetime=lifetime,
                name="test-worker",
            )
            with (
                self.subTest(profile=profile),
                patch.object(worker, "get_config", return_value={"WOODPECKER_AGENT_SECRET": "s"}),
                patch.object(worker, "create_in_candidates") as create,
            ):
                self.assertEqual(worker.cmd_create(args), 1)
                create.assert_not_called()


class ListTests(unittest.TestCase):
    def test_json_listing_names_ci_workers_with_status(self):
        with (
            patch.object(worker, "get_config", return_value={}),
            patch.object(
                worker, "run_gcloud", return_value=subprocess.CompletedProcess([], 0, stdout="[]")
            ) as run,
        ):
            self.assertEqual(worker.cmd_list(argparse.Namespace(project="p", json=True)), 0)
        args = run.call_args.args[0]
        self.assertIn("--filter=labels.role=ci-worker", args)
        self.assertIn("--format=json(name,zone,status)", args)


class DestroyTests(unittest.TestCase):
    def test_destroy_discovers_fallback_zone(self):
        result = subprocess.CompletedProcess(
            [], 0, stdout=json.dumps([{"name": "test", "zone": "zones/us-central1-b"}])
        )
        with (
            patch.object(worker, "get_config", return_value={}),
            patch.object(
                worker,
                "run_gcloud",
                side_effect=[result, subprocess.CompletedProcess([], 0, stdout="")],
            ) as run,
            patch.object(
                worker.subprocess,
                "run",
                return_value=subprocess.CompletedProcess([], 0, stdout="[]"),
            ),
        ):
            self.assertEqual(
                worker.cmd_destroy(argparse.Namespace(project=None, zone=None, name="test")), 0
            )
            self.assertIn("--zone=us-central1-b", run.call_args_list[1].args[0])

    def test_destroy_already_absent_worker_only_cleans_headscale(self):
        with (
            patch.object(worker, "get_config", return_value={}),
            patch.object(
                worker, "run_gcloud", return_value=subprocess.CompletedProcess([], 0, stdout="[]")
            ) as run,
            patch.object(
                worker.subprocess,
                "run",
                return_value=subprocess.CompletedProcess([], 0, stdout="[]"),
            ),
        ):
            self.assertEqual(
                worker.cmd_destroy(argparse.Namespace(project=None, zone=None, name="test")), 0
            )
            self.assertEqual(run.call_count, 1)

    def test_destroy_does_not_guess_when_worker_name_is_ambiguous(self):
        result = subprocess.CompletedProcess(
            [],
            0,
            stdout=json.dumps(
                [
                    {"name": "test", "zone": "zones/us-central1-a"},
                    {"name": "test", "zone": "zones/us-central1-b"},
                ]
            ),
        )
        with (
            patch.object(worker, "get_config", return_value={}),
            patch.object(worker, "run_gcloud", return_value=result) as run,
        ):
            with self.assertRaises(RuntimeError):
                worker.cmd_destroy(argparse.Namespace(project=None, zone=None, name="test"))
            self.assertEqual(run.call_count, 1)


class ProvisionTelemetryTests(unittest.TestCase):
    def test_create_emits_profile_label_and_structured_result_json(self):
        import io
        from contextlib import redirect_stdout

        error = subprocess.CalledProcessError(1, "gcloud", stderr="ZONE_RESOURCE_POOL_EXHAUSTED")
        success = subprocess.CompletedProcess([], 0, stdout="NAME  ZONE\ntest-vm  us-west4-a\n")
        buf = io.StringIO()
        with (
            patch.object(worker, "get_config", return_value={"WOODPECKER_AGENT_SECRET": "sec"}),
            patch.object(worker, "generate_headscale_key", return_value="hs-key"),
            patch.object(
                worker,
                "worker_candidates",
                return_value=[
                    ("n2-highcpu-8", "northamerica-northeast2-a"),
                    ("e2-highcpu-8", "us-west4-a"),
                ],
            ),
            patch.object(worker, "run_gcloud", side_effect=[error, success]) as run,
            redirect_stdout(buf),
        ):
            rc = worker.cmd_create(
                argparse.Namespace(
                    profile="medium",
                    name="gcp-spot-medium-1",
                    project=None,
                    zone=None,
                    machine_type=None,
                    labels=None,
                    lifetime=None,
                )
            )
        self.assertEqual(rc, 0)
        self.assertIn(
            "--labels=role=ci-worker,managed-by=woodpecker,profile=medium",
            run.call_args.args[0],
        )
        marker = next(
            line for line in buf.getvalue().splitlines() if line.startswith("CI_WORKER_RESULT_JSON=")
        )
        payload = json.loads(marker.split("=", 1)[1])
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["machine_type"], "e2-highcpu-8")
        self.assertEqual(payload["zone"], "us-west4-a")
        self.assertEqual(payload["region"], "us-west4")
        self.assertEqual(len(payload["attempts"]), 2)
        self.assertEqual(payload["attempts"][0]["reason"], "stockout")
        self.assertTrue(payload["attempts"][1]["ok"])


if __name__ == "__main__":
    unittest.main()
