# Live Verification Handoff & Defect Media (`pr-assets`)

Read this file only when setting up or running a **Tier 2** (Claude Opus 5.5 `medium` live UI walkthrough) or **Tier 3** (Codex GPT Sol live CLI/MCP probe) verification pass.

## Strict Context-Saving Handoff Split

Never spend scarce Claude Opus or Codex context on git plumbing, dependency installs, or server startup/teardown:

1. **Gemini 4 Neon (Prep):**
   - Checks out/merges the PR (or combined batch head) in an isolated worktree.
   - Starts the `dev` stack / Vite dev server (or reuses an already-healthy `dev` API on `:8201` for pure-UI PRs so no extra Docker stack boots), verifies `doctor` / HTTP health, and prepares test credentials.
   - Passes the live URL, route list, and relevant `.agents/skills/verify-polyweb/features/*.md` path(s) to the specialist tester.
2. **Specialist Tester (Live Execution Only):**
   - **Tier 2 — Claude Opus 5.5 (`medium`):** Drives the live app via `.agents/skills/verify-polyweb/scripts/control-polyweb.mjs` like a real user — clicking through real flows, testing keyboard Tab/focus-trap, Escape, backdrop clicks, dropdown bounds, dark + light themes, `1440×900` + `1024×768` viewports, and inspecting console/network errors. Never relies on static screenshots alone.
   - **Tier 3 — Codex GPT Sol (`high`):** Runs read-only security/concurrency diff audit or live adversarial CLI/MCP probes against the pre-started stack *only after* required CI and Gemini Neon R1 review are green.
3. **Defect Evidence Capture (When Live Behavior Contradicts PR Claims):**
   - Whenever live testing uncovers a bug, layout regression, or mismatch against the PR's attached screenshots, the tester captures contradicting PNG screenshot(s) and/or WebM video (`control-polyweb run ... --video --out /tmp/review-media`) and returns the exact local file paths + step transcript.
4. **Gemini 4 Neon (Publish & Teardown):**
   - Tears down the Vite process / worktree Docker stack cleanly by PID / Compose project name (never touching production `polyweb` or pre-existing shared stacks).
   - Publishes any defect PNGs/WebMs onto the repo's `pr-assets` branch under `review-pr-<N>/` using a temporary worktree (per `.agents/skills/pull-request-message/SKILL.md`), and embeds the raw GitHub URLs directly in the attributed PR review comment (`> [!NOTE]\n> 🤖 **<model> responding on behalf of <user>**`).
