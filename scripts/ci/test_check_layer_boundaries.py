"""Checks for the deterministic package import-boundary gate."""

from __future__ import annotations

import contextlib
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path

import check_layer_boundaries

BACKEND_DIR = "src/polyweb"
MOCK_DIR = "polyweb-provider-mock/src/polyweb_provider_mock"
BACKEND_PACKAGES = (
    "routers",
    "mcp",
    "cli",
    "services",
    "adapters",
    "persistence",
    "infrastructure",
    "models",
    "configuration",
)
MOCK_MODULES = (
    "models",
    "settings",
    "windows",
    "content",
    "corpus",
    "db",
    "access",
    "faults",
    "store",
    "pipeline",
    "scenarios",
    "openrouter_jev",
    "admin",
    "app",
    "server",
    "cli",
)
MOCK_PROVIDERS = ("base", "_exa_firecrawl_common", "_parallel_account", "exa", "tavily")


class LayerBoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.write(f"{BACKEND_DIR}/__init__.py", "from polyweb.models.contracts import Contract\n")
        for package in BACKEND_PACKAGES:
            self.write(f"{BACKEND_DIR}/{package}/__init__.py", "")
            self.write(f"{BACKEND_DIR}/{package}/module.py", "")
        self.write(f"{MOCK_DIR}/__init__.py", "")
        for module in MOCK_MODULES:
            self.write(f"{MOCK_DIR}/{module}.py", "")
        self.write(f"{MOCK_DIR}/providers/__init__.py", "")
        for module in MOCK_PROVIDERS:
            self.write(f"{MOCK_DIR}/providers/{module}.py", "")

    def write(self, rel_path: str, text: str) -> Path:
        path = self.root / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def backend(self, module: str, text: str) -> None:
        self.write(f"{BACKEND_DIR}/{module}", text)

    def mock(self, module: str, text: str) -> None:
        self.write(f"{MOCK_DIR}/{module}", text)

    def run_main(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = check_layer_boundaries.main(["--root", str(self.root), *argv])
        return status, out.getvalue(), err.getvalue()

    def violations(self, *argv: str) -> list[tuple[str, int, str, str]]:
        out = self.root / "report.json"
        self.run_main("--json-out", str(out), *argv)
        report = json.loads(out.read_text())
        return [
            (item["path"], item["line"], item["rule"], item["target"])
            for item in report["violations"]
        ]

    def test_clean_tree_passes_and_still_writes_an_empty_json_report(self) -> None:
        self.backend("services/module.py", "from polyweb.persistence.module import x\n")
        self.backend("routers/module.py", "from polyweb.services.module import x\n")
        self.backend("infrastructure/module.py", "from polyweb.configuration.module import x\n")
        self.backend("adapters/module.py", "from polyweb.infrastructure.module import x\n")
        out = self.root / "test_reports/lint/python-layer-boundaries.json"
        status, stdout, _ = self.run_main("--json-out", str(out))
        self.assertEqual(status, 0)
        self.assertIn("0 layer-boundary violations in 0 of", stdout)
        report = json.loads(out.read_text())
        self.assertEqual(report["violations"], [])
        self.assertEqual(
            [item["package"] for item in report["packages"]], ["polyweb", "polyweb_provider_mock"]
        )
        self.assertIn("plugin-isolation", report["rules"])

    def test_upward_imports_fail_downward_only(self) -> None:
        self.backend("configuration/module.py", "from polyweb.infrastructure.module import x\n")
        self.backend("persistence/module.py", "import polyweb.services.module\n")
        self.backend("services/module.py", "from polyweb.cli import module\n")
        status, out, _ = self.run_main("--package", "polyweb")
        self.assertEqual(status, 1)
        self.assertIn(
            "src/polyweb/configuration/module.py:1: downward-only: "
            "polyweb.configuration.module imports polyweb.infrastructure.module",
            out,
        )
        self.assertEqual(
            self.violations("--package", "polyweb"),
            [
                (
                    "src/polyweb/configuration/module.py",
                    1,
                    "downward-only",
                    "polyweb.infrastructure.module",
                ),
                (
                    "src/polyweb/persistence/module.py",
                    1,
                    "downward-only",
                    "polyweb.services.module",
                ),
                ("src/polyweb/services/module.py", 1, "downward-only", "polyweb.cli.module"),
            ],
        )

    def test_function_local_type_checking_relative_and_import_module_all_count(self) -> None:
        self.backend(
            "persistence/module.py",
            "from typing import TYPE_CHECKING\n"
            "from importlib import import_module\n"
            "if TYPE_CHECKING:\n"
            "    from ..services import module\n"
            "def load():\n"
            "    from polyweb.routers.module import x\n"
            "    return import_module('polyweb.mcp.module')\n",
        )
        self.assertEqual(
            self.violations("--package", "polyweb"),
            [
                (
                    "src/polyweb/persistence/module.py",
                    4,
                    "downward-only",
                    "polyweb.services.module",
                ),
                ("src/polyweb/persistence/module.py", 6, "downward-only", "polyweb.routers.module"),
                ("src/polyweb/persistence/module.py", 7, "downward-only", "polyweb.mcp.module"),
            ],
        )

    def test_transport_packages_do_not_import_each_other(self) -> None:
        self.backend("routers/module.py", "from polyweb.mcp.module import x\n")
        self.backend("cli/module.py", "from polyweb.routers.module import x\n")
        self.assertEqual(
            [item[2] for item in self.violations("--package", "polyweb")],
            ["transport-isolation", "transport-isolation"],
        )

    def test_models_and_package_root_import_only_models(self) -> None:
        self.backend("models/module.py", "from polyweb.configuration.module import x\n")
        self.backend("__init__.py", "from polyweb.configuration.module import x\n")
        self.backend("configuration/module.py", "from polyweb.models.module import x\n")
        self.assertEqual(
            self.violations("--package", "polyweb"),
            [
                ("src/polyweb/__init__.py", 1, "pure-models", "polyweb.configuration.module"),
                ("src/polyweb/models/module.py", 1, "pure-models", "polyweb.configuration.module"),
            ],
        )

    def test_vendor_isolation_between_data_packages(self) -> None:
        self.backend("adapters/module.py", "from polyweb.persistence.module import x\n")
        self.backend("persistence/module.py", "from polyweb.adapters.module import x\n")
        self.backend("infrastructure/module.py", "from polyweb.adapters import module\n")
        self.backend("services/module.py", "from polyweb.adapters.module import x\n")
        self.assertEqual(
            [item[0] for item in self.violations("--package", "polyweb")],
            [
                "src/polyweb/adapters/module.py",
                "src/polyweb/infrastructure/module.py",
                "src/polyweb/persistence/module.py",
            ],
        )

    def test_root_reexport_is_allowed_but_unknown_subpackage_is_not(self) -> None:
        self.backend(
            "services/module.py", "from polyweb import Contract\nfrom polyweb import extra\n"
        )
        self.backend("extra/__init__.py", "")
        self.assertEqual(
            self.violations("--package", "polyweb"),
            [
                ("src/polyweb/extra/__init__.py", 1, "unlayered-package", ""),
                ("src/polyweb/services/module.py", 2, "unlayered-package", "polyweb.extra"),
            ],
        )

    def test_backend_and_mock_never_import_each_other(self) -> None:
        self.backend("services/module.py", "import polyweb_provider_mock.app\n")
        self.mock("store.py", "from polyweb.models.module import x\n")
        self.assertEqual(
            [(item[0], item[2]) for item in self.violations()],
            [
                (f"{MOCK_DIR}/store.py", "package-isolation"),
                ("src/polyweb/services/module.py", "package-isolation"),
            ],
        )

    def test_alembic_revisions_and_extra_excludes_are_skipped(self) -> None:
        self.backend("persistence/migrations/versions/0001.py", "from polyweb.services import x\n")
        self.backend("configuration/generated.py", "from polyweb.services.module import x\n")
        self.assertEqual(self.run_main("--package", "polyweb")[0], 1)
        status, _, _ = self.run_main(
            "--package", "polyweb", "--exclude", "src/polyweb/configuration/generated.py"
        )
        self.assertEqual(status, 0)

    def test_mock_foundations_import_no_upper_module(self) -> None:
        self.mock("models.py", "from polyweb_provider_mock.store import MockStore\n")
        self.mock("faults.py", "from . import pipeline\n")
        self.mock("db.py", "from polyweb_provider_mock.providers import base\n")
        self.mock("corpus.py", "from polyweb_provider_mock.content import normalize_query\n")
        self.mock("windows.py", "from polyweb_provider_mock.content import x\n")
        self.mock("store.py", "from polyweb_provider_mock.providers.base import ProviderPlugin\n")
        self.assertEqual(
            self.violations("--package", "polyweb_provider_mock"),
            [
                (
                    f"{MOCK_DIR}/db.py",
                    1,
                    "mock-foundations",
                    "polyweb_provider_mock.providers.base",
                ),
                (f"{MOCK_DIR}/faults.py", 1, "mock-foundations", "polyweb_provider_mock.pipeline"),
                (f"{MOCK_DIR}/models.py", 1, "mock-foundations", "polyweb_provider_mock.store"),
            ],
        )
        self.mock("corpus.py", "from polyweb_provider_mock.openrouter_jev import OPENROUTER_HOST\n")
        self.assertIn(
            (
                f"{MOCK_DIR}/corpus.py",
                1,
                "mock-foundations",
                "polyweb_provider_mock.openrouter_jev",
            ),
            self.violations("--package", "polyweb_provider_mock"),
        )
        self.mock("corpus.py", "from polyweb_provider_mock.app import create_app\n")
        self.assertIn(
            (f"{MOCK_DIR}/corpus.py", 1, "mock-foundations", "polyweb_provider_mock.app"),
            self.violations("--package", "polyweb_provider_mock"),
        )

    def test_mock_plugins_import_no_entry_point_or_other_plugin(self) -> None:
        self.mock(
            "providers/exa.py",
            "from polyweb_provider_mock import content\n"
            "from polyweb_provider_mock.providers._exa_firecrawl_common import iso_ms\n"
            "from polyweb_provider_mock.providers import _parallel_account as account\n"
            "from polyweb_provider_mock.providers.base import ProviderPlugin\n"
            "from polyweb_provider_mock.store import MockStore\n"
            "from polyweb_provider_mock.providers import tavily\n"
            "from .. import app\n"
            "from polyweb_provider_mock.scenarios import apply\n"
            "from polyweb_provider_mock.openrouter_jev import build_openrouter_jev_app\n",
        )
        self.mock("providers/__init__.py", "import polyweb_provider_mock.providers.exa\n")
        self.assertEqual(
            self.violations("--package", "polyweb_provider_mock"),
            [
                (
                    f"{MOCK_DIR}/providers/__init__.py",
                    1,
                    "plugin-isolation",
                    "polyweb_provider_mock.providers.exa",
                ),
                (
                    f"{MOCK_DIR}/providers/exa.py",
                    6,
                    "plugin-isolation",
                    "polyweb_provider_mock.providers.tavily",
                ),
                (
                    f"{MOCK_DIR}/providers/exa.py",
                    7,
                    "plugin-isolation",
                    "polyweb_provider_mock.app",
                ),
                (
                    f"{MOCK_DIR}/providers/exa.py",
                    8,
                    "plugin-isolation",
                    "polyweb_provider_mock.scenarios",
                ),
                (
                    f"{MOCK_DIR}/providers/exa.py",
                    9,
                    "plugin-isolation",
                    "polyweb_provider_mock.openrouter_jev",
                ),
            ],
        )

    def test_unknown_mock_module_is_unlayered(self) -> None:
        self.mock("extra.py", "")
        self.mock("app.py", "from polyweb_provider_mock.extra import x\n")
        self.assertEqual(
            [item[2] for item in self.violations("--package", "polyweb_provider_mock")],
            ["unlayered-package", "unlayered-package"],
        )

    def test_report_is_sorted_by_path_then_line_and_deduplicated(self) -> None:
        self.backend(
            "persistence/module.py",
            "from polyweb.services.module import a\nfrom polyweb.services.module import b, c\n",
        )
        self.backend("configuration/module.py", "from polyweb.services.module import a\n")
        self.assertEqual(
            [(item[0], item[1]) for item in self.violations("--package", "polyweb")],
            [
                ("src/polyweb/configuration/module.py", 1),
                ("src/polyweb/persistence/module.py", 1),
                ("src/polyweb/persistence/module.py", 2),
            ],
        )

    def test_missing_package_folder_and_syntax_error_are_usage_errors(self) -> None:
        shutil.rmtree(self.root / MOCK_DIR)
        status, _, err = self.run_main()
        self.assertEqual(status, 2)
        self.assertIn(f"Package folder does not exist: {MOCK_DIR}", err)
        self.backend("services/broken.py", "def broken(:\n")
        status, _, err = self.run_main("--package", "polyweb")
        self.assertEqual(status, 2)
        self.assertIn("Cannot parse src/polyweb/services/broken.py", err)

    def test_unknown_package_choice_is_rejected(self) -> None:
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            check_layer_boundaries.main(["--package", "other"])


if __name__ == "__main__":
    unittest.main()
