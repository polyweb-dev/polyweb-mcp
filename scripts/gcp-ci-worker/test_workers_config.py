"""workers.toml validation and .env secret filtering. No cloud access."""

import copy
import re
import tempfile
import tomllib
import unittest
from pathlib import Path

import workers_config

REPO = Path(__file__).resolve().parents[2]
with open(workers_config.CONFIG_FILE, "rb") as f:
    COMMITTED = tomllib.load(f)


def parse_with(edit):
    data = copy.deepcopy(COMMITTED)
    edit(data)
    return workers_config.parse_settings(data)


class CommittedConfigTests(unittest.TestCase):
    def test_committed_file_is_valid(self):
        settings = workers_config.load_settings()
        self.assertEqual(settings.max_total_cpus, 200)
        self.assertEqual(
            settings.size_profiles(),
            {"small": "small", "medium": "medium", "standard": "standard", "heavy": "mutation"},
        )

    def test_every_workflow_size_label_has_a_profile(self):
        # A label without a profile leaves its workflow pending forever.
        sizes = workers_config.load_settings().size_profiles()
        workflows = sorted((REPO / ".woodpecker").glob("*.yaml"))
        self.assertTrue(workflows)
        for path in workflows:
            match = re.search(r"^labels:\n(?:  .*\n)*?  size: (\S+)$", path.read_text(), re.M)
            if match:
                with self.subTest(workflow=path.name):
                    self.assertIn(match.group(1), sizes)


class ValidationTests(unittest.TestCase):
    def assert_rejected(self, edit, message):
        with self.assertRaisesRegex(ValueError, message):
            parse_with(edit)

    def test_single_use_must_be_a_boolean(self):
        def edit(data):
            data["profiles"]["mutation"]["single_use"] = "yes"

        self.assert_rejected(edit, "profiles.mutation.single_use must be true or false")

    def test_lifetime_is_one_to_two_hours(self):
        for value in (0, -1, 121, True, "60", 90.5):
            with self.subTest(value=value):

                def edit(data, value=value):
                    data["profiles"]["mutation"]["lifetime_minutes"] = value

                self.assert_rejected(
                    edit, "profiles.mutation.lifetime_minutes must be a whole number from 1 to 120"
                )

    def test_lifetime_defaults_to_an_hour(self):
        lifetimes = workers_config.load_settings().lifetime_minutes()
        self.assertEqual(lifetimes.pop("mutation"), 120)
        self.assertEqual(set(lifetimes.values()), {60})

    def test_machine_must_match_profile_vcpus(self):
        def edit(data):
            data["profiles"]["small"]["candidates"] = ["n2-highcpu-16@us-west4"]

        self.assert_rejected(edit, "n2-highcpu-16 has 16 vCPUs, the profile has 4")

    def test_custom_machine_vcpus_are_checked(self):
        def edit(data):
            data["profiles"]["medium"]["candidates"] = ["n2-custom-4-16384@us-west4"]

        self.assert_rejected(edit, "has 4 vCPUs, the profile has 8")

    def test_candidate_needs_machine_and_region(self):
        def edit(data):
            data["profiles"]["standard"]["candidates"] = ["n2-highcpu-16"]

        self.assert_rejected(edit, "not machine@region")

    def test_size_label_is_unique(self):
        def edit(data):
            data["profiles"]["medium"]["size_label"] = "small"

        self.assert_rejected(edit, "also used by")

    def test_counts_are_positive_whole_numbers(self):
        for value in (0, -1, True, "16", 1.5):
            with self.subTest(value=value):

                def edit(data, value=value):
                    data["autoscaler"]["max_workers"] = value

                self.assert_rejected(edit, "autoscaler.max_workers")

    def test_standard_profile_is_required(self):
        self.assert_rejected(lambda data: data["profiles"].pop("standard"), "profiles.standard")

    def test_missing_section_is_named(self):
        self.assert_rejected(lambda data: data.pop("gcp"), r"\[gcp\]")

    def test_machine_vcpus(self):
        self.assertEqual(workers_config.machine_vcpus("n2-highcpu-4"), 4)
        self.assertEqual(workers_config.machine_vcpus("e2-custom-8-16384"), 8)
        self.assertIsNone(workers_config.machine_vcpus("custom"))


class SecretTests(unittest.TestCase):
    def test_only_secrets_are_read_and_the_rest_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = Path(tmp) / ".env"
            env.write_text(
                '# comment\nWOODPECKER_API_TOKEN="token"\nMAX_WORKERS="4"\n'
                "GCP_IMAGE_FAMILY=old\nGCP_SERVICE_ACCOUNT_KEY=/key.json\n"
            )
            secrets, ignored = workers_config.load_secrets(env)
        self.assertEqual(
            secrets, {"WOODPECKER_API_TOKEN": "token", "GCP_SERVICE_ACCOUNT_KEY": "/key.json"}
        )
        self.assertEqual(ignored, ["GCP_IMAGE_FAMILY", "MAX_WORKERS"])

    def test_missing_env_file_is_empty(self):
        self.assertEqual(workers_config.load_secrets(Path("/nonexistent/.env")), ({}, []))


if __name__ == "__main__":
    unittest.main()
