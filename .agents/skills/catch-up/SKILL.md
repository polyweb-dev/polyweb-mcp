---
name: catch-up
description: Re-enter a Polyweb thread or PR: DROP vs CONTINUE check, conceptual-drift modernize audit, takeover attribution, and 15s ELI5 brief.
---

# Catch Up

Structured protocol for re-entering an idle Polyweb thread, resuming a stale branch/PR, auditing drift against `origin/main`, or taking over another contributor's work. Adapted under MIT from `t3dotgg/tstack` (`catch-up`, `modernize`, `takeover`) — see `LICENSE`.

## 1. Ground Truth First

Before editing code, rebasing, or repeating prior claims, inspect live state:

```bash
git fetch origin main
git status -sb
git log --oneline -n 10 origin/main
gh pr view --json number,state,isDraft,baseRefName,headRefOid,mergeable,reviewDecision,reviews,comments 2>/dev/null || true
```

Also inspect open/recently merged PRs touching the same files (`gh pr list --state all --limit 20`) and the linked Plane work item (`POLYWEBMCP-<N>`) if one exists. Never treat old thread messages as current ground truth.

## 2. `DROP` vs. `CONTINUE` Check

Compare this thread's goal against live `origin/main` and GitHub:

- **`DROP`** if `origin/main` already contains the fix/feature, another PR supersedes it, or the underlying requirement was cancelled.
  1. Close this thread's obsolete PRs/issues (`gh pr close` / `gh issue close`) with a concise note linking the superseding commit or PR.
  2. If a teammate's PR supersedes ours, leave a short handoff comment on their PR (using the attribution banner in `.agents/skills/pull-request-message/SKILL.md`) flagging any edge cases, tests, or findings worth preserving.
  3. Stop any task-started background processes or worktree Docker stacks **strictly by their recorded handle or Compose project name** (e.g., `scripts/linux/stack.sh dev down` or recorded PID — never broad `pkill` and never `docker compose down` on the `polyweb` production project).
  4. Unwatch any watched PR from this thread (`unwatch_pull_request`).
  5. Settle the T3 Code thread (`t3_thread_organize`).
- **`CONTINUE`** if the work is still needed and not superseded — proceed to Step 3.

## 3. Conceptual-Drift Audit (`MODERNIZE` / `REWORK` / `CLOSE`)

Do **not** blindly rebase a stale branch. First read what changed on `origin/main` since the branch diverged:

```bash
BASE="$(git merge-base HEAD origin/main)"
git log --oneline "$BASE..origin/main"
git diff --stat "$BASE..HEAD"
```

Classify the branch before mutating history:

- **`MODERNIZE`** — the core design still fits `origin/main`, with only mechanical drift (renames, imports, nearby edits):
  1. Pin the pre-rebase head SHA: `OLD_HEAD="$(git rev-parse HEAD)"`
  2. Rebase onto `origin/main`: `git rebase origin/main`
  3. Audit every conflict resolution with `git range-diff "$BASE..$OLD_HEAD" "origin/main..HEAD"` to verify no silent behavior loss.
  4. Re-run static gates and required Woodpecker suites (`uv run python scripts/ci/check_required_ci.py --list`, running `code-quality-crap` in Wave 2 with `--crap-scope` after coverage suites upload).
  5. Push safely with a pinned lease:
     ```bash
     git push --force-with-lease="refs/heads/$(git branch --show-current):$OLD_HEAD" origin HEAD
     ```
- **`REWORK`** — `origin/main` moved the architecture, contract, or UI pattern underneath the branch so conflict resolution would bolt old assumptions onto new code. Stop, explain the conceptual drift, and propose a clean re-implementation off `origin/main` (closing the stale PR once replaced).
- **`CLOSE`** — drift made the branch obsolete or contradictory to `main`. Execute the `DROP` checklist above.

## 4. `takeover` Rules

When inheriting a branch or PR started by another contributor or agent:

- **Preserve authorship:** keep existing commits' original Git authors (`git commit --author ...` or preserving commits during rebase) and add `Co-authored-by: Name <email>` trailers rather than squashing away credit.
- **Credit in the PR body:** explicitly acknowledge the original contributor in the PR summary.
- **Context, not proof:** treat prior handoff notes, checklists, and comments as context only — re-read the full diff, re-verify claims against the current codebase, and run checks on the current HEAD yourself.

## 5. 15-Second ELI5 Brief

End every catch-up pass with a scannable brief so the user can decide in 15 seconds:

```markdown
- **What this is:** <one plain-language sentence>
- **Where it's at:** <branch/PR state, drift verdict (CONTINUE/MODERNIZE/REWORK/DROP), CI & review status>
- **What's left:** <concrete remaining blockers or tasks>
- **Next step:** <recommended action first; list alternatives only if a user decision is required>
```
