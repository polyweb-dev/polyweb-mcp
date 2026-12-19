---
name: pull-request-message
description: Use when creating or updating a pull request, writing a PR body or description, running `gh pr create` or `gh pr edit`, or preparing PR evidence for review. Defines the header block, the ten required sections, the split rule, the blocking red flags, and a copy-paste template that the owner's code-review agent checks.
---

# Pull-request message

The reviewer blocks on missing or wrong *evidence and description*, not only on code (PR #74 was clean code that was blocked for this).

## Before you write it

1. Push the final commit. Get the SHAs: `git rev-parse HEAD` and `git merge-base HEAD origin/main`.
2. Scope numbers: `git diff --stat origin/main...HEAD`. Group the files by area.
3. Pipeline numbers: lightweight PR hygiene checks (PR size `<= 500` code lines, `size:*` labels, test-delta advisories, agent-context budgets, suppression audit) run automatically on GitHub Actions (`.github/workflows/pr-checks.yml`). Use `uv run python scripts/ci/check_required_ci.py --list` as the single source of truth for required Woodpecker suites for the current diff, and trigger each required suite per `.agents/skills/woodpecker-ci` (always pass `workflow`; trigger `code-quality-crap` in **Wave 2** after coverage suites finish with `CRAP_SCOPE` from `--crap-scope`). Runs listed in the header must match the head SHA (or `git patch-id --stable` after a clean rebase).
4. Acceptance criteria: read the linked work item in Plane through the Executor MCP (`plane` integration, `tools.plane.*` in `execute`). Copy the ACs. Do not add or change criteria.
5. Write the body to a file and verify the mandatory **Release compatibility declaration** lines locally before opening or editing any PR targeting `main` (enforced by `.github/workflows/release-compatibility.yml` and `scripts/ci/check_release_compat.py`):
   ```bash
   uv run python -c 'from pathlib import Path; from scripts.ci.check_release_compat import parse_pr_declaration; d, e = parse_pr_declaration(Path("<file>").read_text()); assert not e, e; print(d)'
   ```
   When changing REST routes (`/search`, `/fetch`, `/api/v1/`), MCP tool schemas, or Alembic migrations, also inspect `scripts/ci/check_release_compat.py compare`.
6. Set the body with `gh pr create --body-file <file>` or `gh pr edit <n> --body-file <file>`.

## Header block (first lines of the body)

```
Head SHA: <40-char sha>    Base: <sha> (<branch>)
Linked task: POLYWEBMCP-<N>   (or "none — <reason>")
Suites at head SHA: api-unit #N, api-integration #N, api-bdd #N, api-latency #N, ui-quality #N

Release impact: none|fix|feature|breaking
Affected surfaces: dashboard, rest_api, mcp, database, configuration, docs, none
Upgrade and docs impact: <summary or none>
```

- List only the suites that apply. Every number must be for the head SHA, **except** after a clean rebase of a stacked PR whose `git patch-id --stable` is unchanged from the verified commit (cite as `patch-id verified @ <old-sha>`).
- An older run whose patch changed: label it `stale @ <sha>` and say why it is still relevant.
- No head-SHA (or `patch-id`-verified) run = the PR is blocked, whatever the code quality.
- **Release compatibility declaration** (`scripts/ci/check_release_compat.py`): all three lines are mandatory on every PR. `Release impact:` must be a single lowercase token (`none`, `fix`, `feature`, or `breaking`) with no trailing commentary; `Affected surfaces:` lists one or more comma- or space-separated tokens from `dashboard`, `rest_api`, `mcp`, `database`, `configuration`, `docs`, `none`; `Upgrade and docs impact:` is non-empty text (or `none` if N/A). Breaking REST/MCP changes also require the `breaking-approved` PR label, and published Alembic migrations are append-only.

## Section rules (2–10; the header is 1; add a one-paragraph Summary first)

2. **Scope** — table by area: `src/polyweb`, `tests`, `polyweb-ui`, `polyweb-docs`, `scripts`, compose/env, instruction files (`AGENTS.md`, skills). Files and `+/-` lines per row. List what was **added**, not only what was removed. Every touched area gets a row.
3. **Behavior changes** — per change: what, who is affected, how to verify, how to roll back. Always list changes to startup requirements, config precedence, API response shapes, and UI policy. Write "None" only when it is true, and say why.
4. **Contract changes** — every added, removed, or renamed request/response field goes in the table. A removed field needs a deprecation path or "breaking, accepted because …".
5. **Upgrade / migration** — exact steps for an existing deployment, the doc file path that states them, and whether a release note exists. A new required env var or a new startup failure is a migration item.
6. **Acceptance criteria** — link the task; map each AC to evidence (test name, pipeline #, or `file:line`). No task: say why and list the intended behavior. Never invent criteria.
7. **Test evidence** — failing-before test and its failure; passing-after run; pipeline numbers. For every deleted test, name the surviving test `file::test_name` ("duplicates removed" without a survivor = coverage loss). For contract changes, assert removed fields are **absent**.
8. **Manual / visual** — **UI or user-visible behavior changes (all PR sizes, `XS`–`XXL`):** include before/after screenshots and video from the running `dev` stack (`control-polyweb run ... --video`, `.agents/skills/verify-polyweb/SKILL.md`), or mark `"not visually verified — needs owner check"`. Never claim manual testing that did not happen.
   **Pure backend / internal bug fixes (no UI or visual surface change):** a concrete before/after reproduction example in the PR body or a PR comment (exact API/MCP request and response transcript, CLI output, or failing-before → passing-after trace/DB rows demonstrating the unintended behavior and its fix) satisfies the proof requirement—full Docker UI video capture is not required unless the fix verifiably changes visible dashboard behavior. Changes that only add tests or restructure code without changing behavior: write `"No user-visible change"` (UI refactors still show before/after screenshots proving nothing moved).

   **Media capture & `pr-assets` publishing workflow** (see `.agents/skills/verify-polyweb/SKILL.md` to start the worktree `dev` stack and Vite server):
   ```bash
   # 1. Capture PNG screenshots and WebM video (< 10 MB) against the worktree dev stack:
   alias control-polyweb="$PWD/.agents/skills/verify-polyweb/scripts/control-polyweb.mjs"
   control-polyweb visit '/p/{alpha}/activity' --auth admin --viewport 1440x900 --out /tmp/pr-media
   control-polyweb run steps.json --video --out /tmp/pr-media

   # 2. Publish onto an orphan pr-assets/<branch-with-dashes> branch via a temp worktree
   #    (never switches or dirties the feature branch):
   NAME="<branch-with-dashes>"
   git worktree add --orphan -b "pr-assets/$NAME" "/tmp/pr-assets-$NAME"
   # If pr-assets/$NAME already exists, run instead: git worktree add "/tmp/pr-assets-$NAME" "pr-assets/$NAME"
   cp /tmp/pr-media/*.png /tmp/pr-media/*.webm "/tmp/pr-assets-$NAME/"
   git -C "/tmp/pr-assets-$NAME" add .
   git -C "/tmp/pr-assets-$NAME" commit -m "Add PR media for $NAME"
   git -C "/tmp/pr-assets-$NAME" push -u origin "pr-assets/$NAME"
   git worktree remove "/tmp/pr-assets-$NAME"
   ```
   Embed in the PR body (matching PR #96; GitHub Markdown does not render raw `.webm` inside `![]()`, so link videos as bullets):
   ```markdown
   ![Caption](https://raw.githubusercontent.com/polyweb-dev/polyweb-mcp/pr-assets/<name>/<file>.png)
   - Video proof: [<label>.webm](https://raw.githubusercontent.com/polyweb-dev/polyweb-mcp/pr-assets/<name>/<file>.webm)
   ```
9. **Deferrals** — every known gap with its Plane work item ID (`POLYWEBMCP-<N>`) and one line of scope. No silent TODOs, no "tracked later" without an ID.
10. **Out of scope** — what you deliberately did not do.

## Split, stacking & tiered-ceremony rules

- **One concern per PR (`<= 500` effective code lines):** if a PR mixes dead-code removal with features or contract changes, split it. If an exception is justified, add the `size-override` PR label (or `PR_SIZE_ALLOW_LARGE=1` on Woodpecker) and explain why in the Summary.
- **Keep stacks shallow (`<= 3` PRs deep):** merge green foundation slices into `main` continuously behind feature flags or unused modules instead of stacking deep chains that invalidate downstream SHAs on every review round. Close superseded PRs immediately when opening a replacement stack.
- **Test signal:** proof in Verification is not a permanent test. If the `<!-- polyweb-test-delta -->` advisory triggers (net >=300 test lines or >=10 test cases), trim redundant branches and fold cases into existing tables before merging.
- **Tiered template:**
  - **Fast track (`size:XS`, `size:S`, or `size:M` — `<100` code lines, `Release impact: none|fix`, no contract/migration change):** use only the Header block + **Summary**, **Scope**, and **Verification** (keeping before/after photo + video proof whenever UI or user-visible behavior changes; omit empty sections rather than padding boilerplate).
  - **Full 10-section template:** required for `size:L+`, features, migrations, security boundaries, or breaking changes.

## Blocking red flags

Do not submit while any of these is true:

- "Behaviour is unchanged" when behavior changed.
- Missing or invalid `Release impact`, `Affected surfaces`, or `Upgrade and docs impact` declaration lines, or a failing GitHub `Release compatibility` check (`scripts/ci/check_release_compat.py`).
- CI numbers from a different SHA without a matching `git patch-id --stable` verification.
- New lint, file-length, or CRAP violations introduced by the PR (existing ones are listed in the CI reports; do not add to them).
- Deleted tests without a named survivor.
- Added/removed public fields without a contract table.
- New required config without an upgrade note.
- UI or user-visible behavior change (any PR size) with no before/after screenshot/video and no explicit "unverified".
- A pure backend bug fix with no concrete before/after reproduction example (transcript, failing-before trace, or PR comment demonstrating the unintended behavior).
- A "cleanup" PR that contains features.
- A tautological or text-count test presented as coverage.

## PR comments & attribution

Adapted under MIT from `t3dotgg/tstack` (`leaving-pr-comments`) — see `LICENSE`.

- **Attribution banner (mandatory on all agent-authored GitHub comments):**
  ```md
  > [!NOTE]
  > 🤖 **<model> responding on behalf of <user>**
  ```
- **Secrets check first:** scan the comment body for API keys, tokens, credentials, private hostnames, or local secret paths before posting.
- **Lead with the conclusion:** state the verdict, fix, or answer in the first sentence; cite concrete code (`file:line`), commits, or Woodpecker/GitHub check runs rather than vague summaries.
- **Verify before resolving:** confirm the returned comment URL from `gh` / GitHub API succeeded before resolving the corresponding review thread.

## Template

```markdown
Head SHA: <40-char sha>    Base: <sha> (<branch>)
Linked task: POLYWEBMCP-<N>   (or "none — <reason>")
Suites at head SHA: api-unit #N, api-integration #N, api-bdd #N, api-latency #N, ui-quality #N

Release impact: none|fix|feature|breaking
Affected surfaces: dashboard, rest_api, mcp, database, configuration, docs, none
Upgrade and docs impact: <summary or none>

## Summary
<one paragraph: what this PR does and why>

## Scope
| Area | Files | +/- | What changed |
|---|---|---|---|

## Behavior changes
- <change> — affects <who>; verify with <how>; rollback <how>
(or: None. <why that is true>)

## Contract changes
| Endpoint | Field | Before → After | Consumer updated | External impact | Docs |
|---|---|---|---|---|---|

## Upgrade / migration
- <step> — documented in <path>; release note: <yes/no + path>

## Acceptance criteria
Linked task: POLYWEBMCP-<N>
- [ ] AC1 — evidence: `tests/...::test_name` / pipeline #N

## Test evidence
- Failing before: `tests/...::test_name` — <failure>
- Passing after: <run> / pipeline #N
- Deleted tests and survivors: `old` → `new::test_name`
- Stale runs: #N @ <sha> (why still relevant)

## Manual / visual
<Before / After media (video + screenshots, or request/response transcripts), "No user-visible change", or "not visually verified — needs owner check">

## Deferrals
- POLYWEBMCP-<N> — <scope>

## Out of scope
- <item>
```
