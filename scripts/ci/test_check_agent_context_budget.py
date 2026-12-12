"""Unit and git integration tests for scripts/ci/check_agent_context_budget.py."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_agent_context_budget as budget


class AgentContextBudgetTests(unittest.TestCase):
    def _git(self, cwd: Path, *args: str) -> None:
        subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)

    def test_sync_and_base_growth_enforcement(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            self._git(repo, "init", "-b", "main")
            self._git(repo, "config", "user.email", "ci@example.com")
            self._git(repo, "config", "user.name", "CI")

            (repo / "AGENTS.md").write_text("short rules\n", encoding="utf-8")
            (repo / ".agents/skills/demo").mkdir(parents=True)
            (repo / ".agents/skills/demo/SKILL.md").write_text("skill v1\n", encoding="utf-8")
            self.assertEqual(budget.main(["--root", str(repo), "--update"]), 0)
            self._git(repo, "add", ".")
            self._git(repo, "commit", "-m", "base")

            self._git(repo, "checkout", "-b", "feat")
            (repo / "AGENTS.md").write_text("short rules\nmore text added\n", encoding="utf-8")
            # Fails when budget file is stale
            self.assertEqual(budget.main(["--root", str(repo)]), 1)
            # Updating syncs the file, but --base rejects unapproved growth
            self.assertEqual(budget.main(["--root", str(repo), "--update"]), 0)
            self.assertEqual(budget.main(["--root", str(repo), "--base", "main"]), 1)
            # Explicit --allow-increase permits intentional growth
            self.assertEqual(
                budget.main(["--root", str(repo), "--base", "main", "--allow-increase"]), 0
            )
            # Trimming back below base passes without override
            (repo / "AGENTS.md").write_text("shorter\n", encoding="utf-8")
            self.assertEqual(budget.main(["--root", str(repo), "--update"]), 0)
            self.assertEqual(budget.main(["--root", str(repo), "--base", "main"]), 0)


if __name__ == "__main__":
    unittest.main()
