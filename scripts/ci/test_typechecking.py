"""Exercise the strict type policy through the installed command-line tools."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CONFIGS = (ROOT / "pyproject.toml", ROOT / "polyweb-provider-mock/pyproject.toml")


class TypecheckingTests(unittest.TestCase):
    def check_source(
        self, config: Path, tool: str, source: str
    ) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory(prefix="polyweb-type-policy-") as temporary:
            project = Path(temporary)
            (project / "pyproject.toml").write_bytes(config.read_bytes())
            (project / "src").mkdir()
            (project / "src/policy.py").write_text(source, encoding="utf-8")
            arguments = ["check", "src", "--output-format=concise"]
            if tool == "ty":
                arguments += ["--python", sys.executable]
            return subprocess.run(
                [sys.executable, "-m", tool, *arguments],
                cwd=project,
                env={**os.environ, "TY_UV": "off", "NO_COLOR": "1"},
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
                check=False,
            )

    def test_typed_source_passes_both_tools(self) -> None:
        for config in CONFIGS:
            for tool in ("ty", "ruff"):
                with self.subTest(config=config, tool=tool):
                    result = self.check_source(
                        config, tool, "def identity(value: int) -> int:\n    return value\n"
                    )
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_ty_rejects_any_returns_missing_generics_and_wrong_returns(self) -> None:
        source = (
            "from typing import Any\n\n"
            "def from_dynamic(value: Any) -> int:\n    return value\n\n"
            "def missing_generic(value: list) -> None:\n    pass\n\n"
            'def wrong_return() -> int:\n    return "bad"\n'
        )
        for config in CONFIGS:
            with self.subTest(config=config):
                result = self.check_source(config, "ty", source)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                for rule in ("unsound-return", "missing-type-argument", "invalid-explicit-return"):
                    self.assertIn(f"error[{rule}]", result.stdout)

    def test_ruff_requires_parameter_and_return_annotations(self) -> None:
        for config in CONFIGS:
            with self.subTest(config=config):
                result = self.check_source(
                    config, "ruff", "def identity(value):\n    return value\n"
                )
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("ANN001", result.stdout)
                self.assertIn("ANN201", result.stdout)

    def test_ty_suppressions_are_specific_and_unused_suppressions_fail(self) -> None:
        cases = (
            ('value: int = "bad"  # ty: ignore[invalid-assignment]\n', 0, None),
            ('value: int = "bad"  # ty: ignore\n', 1, "blanket-ignore-comment"),
            ("value: int = 1  # ty: ignore[invalid-assignment]\n", 1, "unused-ignore-comment"),
        )
        for config in CONFIGS:
            for source, status, rule in cases:
                with self.subTest(config=config, source=source):
                    result = self.check_source(config, "ty", source)
                    self.assertEqual(result.returncode, status, result.stdout + result.stderr)
                    if rule is not None:
                        self.assertIn(f"[{rule}]", result.stdout)


if __name__ == "__main__":
    unittest.main()
