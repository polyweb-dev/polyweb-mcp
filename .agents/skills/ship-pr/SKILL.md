---
name: ship-pr
description: Polyweb PR shipping, tiered routing, 5-point scoring, live verification handoff, and post-merge cleanup (full-send, full-stop).
---

# Ship PR

Router for Polyweb PR shipping, review routing, scoring, and merge safety. Adapted under MIT from `t3dotgg/tstack` and `cursor/plugins` (`harness/pstack`) — see `LICENSE`.

**Progressive disclosure:** Read **only** the reference file(s) for your active role — do not load unrelated playbooks into context:

| Your Role / Step | Read Only |
| :--- | :--- |
| Reviewing / scoring a PR (`R1 -> R2`) | `references/scoring-rubric.md` |
| Setting up or running Tier 2/3 live UI/CLI verification + `pr-assets` defect media | `references/live-verification-handoff.md` |
| Batch merges, conflict re-verification, stacked landing, TSV decision log, or VPS cleanup | `references/batch-and-cleanup.md` |
| Formatting PR bodies or attributed GitHub comments | `.agents/skills/pull-request-message/SKILL.md` |

## 1. Autonomy Modes (`full-send` vs. `full-stop`)

- **`full-send` (auto-merge eligible *only* when explicitly granted):** narrow bug fixes with repro, pure refactors with pinned behavior, CI/test fixes, spec-locked backend slices. Requires green required CI, passing rubric, zero blockers. **Never** use `--admin`.
- **`full-stop` (mandatory human approval + explicit human attention flag before merge):**
  - Any PR that changes **API/MCP/CLI response shapes, schemas, wire contracts, or error formats**.
  - Any PR that introduces **architectural shifts, layer/boundary changes, new abstractions/engines, or DB migrations**.
  - New UI/UX patterns or redesigns, experimental PR splits (require human visual **keep / cut / change** sign-off *before* splitting).
  - Auth, vault/CAS, billing/quotas, security/PII redaction boundaries, or any PR whose diff grew meaningfully during review.
  - **Escalation banner:** When reviewing any PR matching the above, lead the summary to the user with a `Human Attention Required` callout naming the exact contract/architecture surface changed, even if CI and engineering scores are green.
- **WIP on pushback (mandatory):** on *any* human pushback or question on an open PR, immediately run `gh pr ready --undo <pr>`, prefix title `WIP:`, and disable auto-merge (`gh pr merge --disable-auto <pr>`) before investigating.

## 2. Relative Usage Budget Routing & Fixed Round Caps

Route review spend using **relative usage capacity ratios** (~10x capacity on **Gemini 4 Neon** vs. **Claude Opus**, ~20x vs. **Codex GPT Sol**):

| Tier | Scope | Route | Max Rounds |
| :--- | :--- | :--- | :---: |
| **Tier 1 (Routine)** | Bug fixes, refactors, CI/tests, spec-locked backend | Gemini 4 Neon author + fresh read-only Gemini 4 Neon (`xhigh`) review + required Woodpecker CI (`scripts/ci/check_required_ci.py --list`). **Zero** Claude/Codex spend. | **2** |
| **Tier 2 (UI / UX & batches)** | User-visible UI/UX features, multi-PR UI batches | Gemini 4 Neon + `ui-bombadil` per slice + **1 late Claude Opus 5.5 (`medium`) live real-user Playwright pass** on the combined head *before* merge (`references/live-verification-handoff.md`). | **3** |
| **Tier 3 (High-risk boundaries)** | Security, PII, OAuth, Vault CAS, billing, public CLI/MCP | Gemini 4 Neon + `formal-tla` + **1 late Codex GPT Sol pass** *only after* CI & Gemini review clear (`references/live-verification-handoff.md`). | **3** |
| **Tier 4 (Irreversible)** | Irreversible architecture, DB migrations, breaking contracts | **1-round 3-provider `council`** (Gemini 4 Neon + Claude Opus + Codex GPT Sol). | **3** |

- **Stop early** if only non-blocking nits remain.
- **Hitting the round limit is NOT approval:** stop, summarize open findings/trade-offs concisely, and escalate to the human.

## 3. CI-Only Verification on the Reviewing VPS

- **Never run full test suites, `uv sync` in fresh worktrees, `pnpm install`, `pnpm build`, or parallel `tsc`/`eslint` runs locally on the VPS.** Offload all suites to **Woodpecker CI** (`.agents/skills/woodpecker-ci/SKILL.md`).
- Locally, run only zero-install stdlib scripts (`python3 -m py_compile`, `bash -n`, `check_pr_size.py`, `check_agent_context_budget.py`, `check_release_compat.py`) — except one bounded live `dev` stack/Vite run for Tier 2/3 verification (always torn down cleanly afterward).
