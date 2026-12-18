---
name: ship-pr
description: Polyweb PR shipping, review routing, 5-point rubric, batch merge safety, and post-merge cleanup (full-send, full-stop).
---

# Ship PR

Standardized shipping, review-routing, scoring, and merge-safety protocol for Polyweb pull requests. Adapted under MIT from `t3dotgg/tstack` and `cursor/plugins` (`harness/pstack`) — see `LICENSE`.

## Autonomy Modes (`full-send` vs. `full-stop`)

- **`full-send` (auto-merge eligible *only* when explicitly granted by the user):**
  - Narrow bug fixes with a concrete reproducer, pure refactors with pinned behavior, CI/test fixes, and spec-locked backend slices.
  - Requires green required CI, passing scoring rubric, and zero open blockers.
  - **Never** bypass branch protection with `--admin`.
- **`full-stop` (mandatory human approval before merge):**
  - New UI/UX patterns or visual redesigns.
  - Experimental PR splits — obtain human visual **keep / cut / change** sign-off *before* splitting a prototype into sub-PRs.
  - Auth, vault, billing, database migrations, or security/PII boundaries.
  - Any PR whose diff grew meaningfully or shifted scope during review.
- **WIP on pushback (mandatory):**
  - On *any* human pushback, concern, or open question on an active PR:
    1. Immediately convert to draft: `gh pr ready --undo <pr>`
    2. Prefix the PR title with `WIP:` (`gh pr edit <pr> --title "WIP: <title>"`)
    3. Disable auto-merge (`gh pr merge --disable-auto <pr>`)
    4. Investigate and address the feedback before marking ready again.

## Relative Model Usage Budget Routing

Route review spend using **relative usage capacity ratios** (~10x usage capacity on **Gemini 4 Neon** vs. **Claude Opus**, ~20x vs. **Codex GPT Sol**). Use provider/model IDs and explicit effort flags from `.agents/skills/subagents/SKILL.md`.

| Tier | Scope | Execution & Review Route |
| :--- | :--- | :--- |
| **Tier 1 (Routine)** | Bug fixes, refactors, CI/tests, spec-locked backend slices | **Gemini 4 Neon** author + fresh read-only **Gemini 4 Neon (`xhigh`)** review + required Woodpecker CI (`uv run python scripts/ci/check_required_ci.py --list`). **Zero** Claude/Codex spend. |
| **Tier 2 (UI / UX & multi-PR batches)** | User-visible UI/UX features, multi-PR frontend batches | **Gemini 4 Neon** + `ui-bombadil` per slice + **1 late Claude Opus 5.5 (`medium`) live real-user test** on the combined integration head *before* merge. **Strict handoff split:** Gemini 4 Neon handles all git checkout/merge, worktree setup, `dev` stack / Vite startup (`doctor` verified healthy), publishing any captured defect media to `pr-assets`, and post-test teardown; Claude Opus receives a live ready URL + `.agents/skills/verify-polyweb/features/*.md` and spends 100% of its context solely driving Playwright (`control-polyweb.mjs`: real clicks, keyboard/focus/Escape, light+dark themes, `1440×900` + `1024×768`, live DOM/console/network telemetry). Whenever live behavior is buggy or contradicts the PR's screenshots, Opus records PNG/WebM evidence (`--out` / `--video`) for Gemini Neon to publish to `pr-assets` and embed directly in the attributed PR review comment. |
| **Tier 3 (High-risk boundaries)** | Security, PII, OAuth, Vault CAS, billing, public CLI/MCP contracts | **Gemini 4 Neon** + `formal-tla` + **1 late Codex GPT Sol audit** *only after* required CI and Gemini review are green (if live CLI/MCP probing is needed, Gemini 4 Neon pre-starts and tears down the stack so Codex spends 100% of its context on security/operator probes). |
| **Tier 4 (Irreversible decisions)** | Irreversible architecture, DB migrations, breaking contracts | **1-round 3-provider `council`** (Gemini 4 Neon + Claude Opus + Codex GPT Sol) to surface disagreements before locking in. |

## Fixed Review Round Caps

- **Tier 1:** hard cap of **2 rounds**.
- **Tier 2 / Tier 3 / Tier 4:** hard cap of **3 rounds**.
- **Stop early** if only non-blocking nits remain.
- **Hitting the round limit is NOT approval:** stop iterating, summarize both sides concisely (open findings, trade-offs, and concrete options), and escalate to the human.

## 5-Point PR Scoring Rubric

Score every review round explicitly (`1`–`5` per dimension) and track round-over-round deltas (`R1 -> R2`) so improvements and regressions are visible:

1. **`Correctness & Edge Cases` (`/5`)** — logic soundness, error paths, concurrency/idempotency, boundary validation, regressions.
2. **`Architecture & Layering` (`/5`)** — respects `.agents/skills/backend-code-structure` / `.agents/skills/frontend-code-structure`, `check_layer_boundaries.py`, `depcruise`, pure core, minimal diff without bolted-on complexity.
3. **`Reuse & Duplication` (`/5`)** — explicitly check Uncle Bob's **Dryer** report (`dry-*.txt` / `scripts/ci/check_dryer_diff.py`), `knip` dead-code hygiene, and reuse of existing `domains/`, `shared/`, and `services/` helpers instead of copy-pasting.
4. **`UI & Feature-Map Fidelity` (`/5`, `N/A` for pure backend)** — cross-check directly against `.agents/skills/verify-polyweb/features/*.md` (layout, theme tokens, plain-language copy, keyboard/focus handling, zero leaked backend enum names).
5. **`Verification & Proof` (`/5`)** — failing-before / passing-after proof, no bloated or tautological tests, required Woodpecker suites green on HEAD (or verified via `git patch-id --stable`).

| Score | Meaning | Concrete Anchor |
| :--- | :--- | :--- |
| **`5/5`** | Exemplary | Clean edge/error handling, `CRAP <= 15`, simplifies or deletes legacy code, Dryer/`knip`/feature-map spotless, direct before/after proof + all required CI green. |
| **`4/5`** | Merge-ready | Sound logic, fits layering (`CRAP <= 30`, `complexity <= 10`), 0 new Dryer clones `>= 0.85`, matches Polyweb UI/feature map, direct proof + required CI green. |
| **`3/5`** | Passable w/ nits | Works cleanly with only non-blocking polish/minor edge notes; zero layer, Dryer, or feature-map contract violations. |
| **`2/5`** | Request changes | User-reachable bug/race, bolted-on guard/scope creep, new Dryer clone `>= 0.85`, leaked raw backend enums/jargon, missing before/after proof, or skipped required CI. |
| **`1/5`** | Hard block | Broken intent, crash, data/secret/PII leak, unapproved UX paradigm shift, layer/CRAP violation, `ui-bombadil` break, or weakened test assertions. |

- **Merge bar:** Overall average **`>= 4.0/5`**, **no dimension `< 3/5`** (a `1/5` or `2/5` in *any* single dimension blocks merge), and **zero open blockers**. Fixing issues raises the affected score; introducing bloat, regressions, or scope creep lowers it.
- **Scorecard clarity:** Report **Engineering Score** (mean of non-CI dimensions) separately from **CI Gate Status** so a PR with clean code waiting on Woodpecker CI (`Engineering: 4.25/5 | CI Gate: MISSING ... | Overall: 3.8/5 — Blocked on CI only`) is clearly distinguished from code defects.
- **Attack-the-Premise escalation:** If a PR stays at **`Reuse & Duplication <= 2/5`** after Round 2 (e.g., repeatedly patching edge cases in a parallel re-implementation of an existing module), stop incremental patching and require consolidating onto the shared domain/infrastructure primitive.

## CI-Only Verification on the Reviewing VPS

- **Never run full test suites, `uv sync` in fresh worktrees, `pnpm install`, `pnpm build`, or parallel `tsc`/`eslint` runs locally on the VPS** (0-swap RAM exhaustion).
- Run all backend/UI tests, linting, typechecking, CRAP/Dryer, BDD, and Bombadil suites on **Woodpecker CI** (see `.agents/skills/woodpecker-ci/SKILL.md`).
- Locally, restrict checks to zero-install stdlib scripts (`python3 -m py_compile`, `bash -n`, `check_pr_size.py`, `check_agent_context_budget.py`, `check_release_compat.py`) — except a single bounded live `dev` stack run for `.agents/skills/verify-polyweb` real-user UI verification (always tear down cleanly afterward).

```markdown
### Review Scorecard (R1 -> R2)
- Correctness & Edge Cases: 3/5 -> 4/5
- Architecture & Layering: 4/5 -> 4/5
- Reuse & Duplication: 3/5 -> 5/5 (Dryer clean, reused `shared/` helper)
- UI & Feature-Map Fidelity: 4/5 -> 4/5 (checked `features/playground.md`)
- Verification & Proof: 4/5 -> 5/5 (required suites green @ `<sha>`)
- **Engineering:** 3.5/5 -> **4.25/5** | **CI Gate:** PASS @ `<sha>` | **Overall:** 3.6/5 -> **4.4/5** | **Blockers:** 0 | **Verdict:** Ready
```

## Batch & Conflict Merge Safety (`shipping` Rule)

- Resolving merge conflicts or batching multiple PRs **invalidates prior review and CI verdicts** (`git patch-id --stable` changes).
- For any conflict-resolved or batched UI/user-visible change, run a **holistic live-app Playwright walkthrough** (`.agents/skills/verify-polyweb/SKILL.md`) plus `ui-bombadil` on the integrated head **before** merging to `main`.
- **Keep stacks `<= 3` PRs deep:** land bottom-up into `main`. After each merge, verify `mergedAt` is populated on the landed PR (`gh pr view <pr> --json mergedAt`) and confirm the next PR retargeted cleanly (`baseRefName == main`) before advancing.

## Multi-PR Decision Log

- Any shipping run touching **`> 2` PRs** must maintain a tab-separated audit log at `.audit/<slug>.tsv` (gitignored/scratch, never committed to `main`):
  ```text
  time	pr	phase	decision	reason	evidence	outcome
  ```
- Before handback, spawn a fresh read-only audit over `.audit/<slug>.tsv` and live GitHub PR state to produce an **Attention** section flagging any skipped gates, score regressions, stale SHAs, or unresolved risks.

## Post-Merge VPS Cleanup

After every merge from the reviewing VPS, run:

```bash
scripts/linux/cleanup_merged_worktrees.sh --dry-run
scripts/linux/cleanup_merged_worktrees.sh
```

This safely removes clean merged worktrees, tears down their `-dev`/`-npd` Docker Compose projects by name, deletes merged local branches, and prunes stale Git metadata without touching `main`, dirty worktrees, or unmerged work.
