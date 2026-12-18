# Batch Merges, Stack Landing, Decision Logs & VPS Cleanup

Read this file when merging multi-PR batches, landing stacked PRs, auditing a multi-PR shipping run, or running post-merge VPS cleanup.

## Batch & Conflict Merge Safety (`shipping` Rule)

- Resolving merge conflicts or batching multiple PRs **invalidates prior review and CI verdicts** (`git patch-id --stable` changes).
- For any conflict-resolved or batched UI/user-visible change, run a **holistic live-app Playwright walkthrough** (`references/live-verification-handoff.md`) plus `ui-bombadil` on the integrated head **before** merging to `main`.
- **Keep stacks `<= 3` PRs deep:** prefer independent PRs off `main` behind flags/unused modules. When stacking is unavoidable, land strictly bottom-up:
  1. Merge only the lowest unmerged verified PR.
  2. Confirm `mergedAt` is populated (`gh pr view <pr> --json mergedAt,baseRefName`) and `baseRefName == main`.
  3. Retarget the next PR to `main`, rebase onto `origin/main`, verify `git patch-id --stable`, and confirm required CI is green on the new HEAD before merging.
  4. Never mutate other branches in the stack while the current PR is landing.

## Multi-PR Decision Log

- Any shipping run touching **`> 2` PRs** must maintain a tab-separated audit log at `.audit/<slug>.tsv` (gitignored/scratch, never committed to `main`):
  ```text
  time	pr	phase	decision	reason	evidence	outcome
  ```
- Before handback, spawn a fresh read-only Gemini 4 Neon audit (escalating to Codex only if Tier 3 security/auth/migration files were touched) over `.audit/<slug>.tsv` and live GitHub PR state to output an **Attention** section listing any skipped gates, score regressions, stale SHAs, or open risks.

## Post-Merge VPS Cleanup

After every merge from the reviewing VPS, run:

```bash
scripts/linux/cleanup_merged_worktrees.sh --dry-run
scripts/linux/cleanup_merged_worktrees.sh
```

This safely removes clean managed worktrees (`~/.t3/worktrees/polyweb-mcp/*` or `polyweb_wt_*`) whose HEAD is an ancestor of `origin/main`, tears down their `-dev`/`-npd` Docker Compose projects by project name, deletes merged local branches, and prunes stale Git metadata without touching `main`, dirty worktrees, or unmerged work.
