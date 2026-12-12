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

    def test_sync_growth_and_skill_body_passthrough(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            self._git(repo, "init", "-b", "main")
            self._git(repo, "config", "user.email", "ci@example.com")
            self._git(repo, "config", "user.name", "CI")

            (repo / "AGENTS.md").write_text("short rules\n", encoding="utf-8")
            (repo / ".agents/skills/verify-demo").mkdir(parents=True)
            skill = repo / ".agents/skills/verify-demo/SKILL.md"
            skill.write_text(
                "---\nname: verify-demo\ndescription: demo\n---\nbody v1\n", encoding="utf-8"
            )
            self.assertEqual(budget.main(["--root", str(repo), "--update"]), 0)
            self._git(repo, "add", ".")
            self._git(repo, "commit", "-m", "base")

            self._git(repo, "checkout", "-b", "feat")
            # Expanding an on-demand skill body passes through without failing sync or base check
            skill.write_text(
                "---\nname: verify-demo\ndescription: demo\n---\n" + ("recipe line\n" * 200),
                encoding="utf-8",
            )
            self.assertEqual(budget.main(["--root", str(repo), "--base", "main"]), 0)

            # Growing always-loaded AGENTS.md fails sync until updated, then fails base growth
            (repo / "AGENTS.md").write_text("short rules\nmore text added\n", encoding="utf-8")
            self.assertEqual(budget.main(["--root", str(repo)]), 1)
            self.assertEqual(budget.main(["--root", str(repo), "--update"]), 0)
            self.assertEqual(budget.main(["--root", str(repo), "--base", "main"]), 1)
            self.assertEqual(
                budget.main(["--root", str(repo), "--base", "main", "--allow-increase"]), 0
            )
            # Trimming back below base passes without override
            (repo / "AGENTS.md").write_text("shorter\n", encoding="utf-8")
            self.assertEqual(budget.main(["--root", str(repo), "--update"]), 0)
            self.assertEqual(budget.main(["--root", str(repo), "--base", "main"]), 0)


if __name__ == "__main__":
    unittest.main()
