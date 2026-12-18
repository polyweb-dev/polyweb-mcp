<!-- CODEGRAPH_START -->
## CodeGraph

In repositories indexed by CodeGraph (a `.codegraph/` directory exists at the repo root), reach for it BEFORE grep/find or reading files when you need to understand or locate code:

- **MCP tool** (when available): `codegraph_explore` answers most code questions in one call — the relevant symbols' verbatim source plus the call paths between them, including dynamic-dispatch hops grep can't follow. Name a file or symbol in the query to read its current line-numbered source. If it's listed but deferred, load it by name via tool search.
- **Shell** (always works): `codegraph explore "<symbol names or question>"` prints the same output.

If there is no `.codegraph/` directory, skip CodeGraph entirely — indexing is the user's decision.
<!-- CODEGRAPH_END -->

## Engineering Principles
- **Attack the premise**: if two fixes sharing the same premise fail the same gate, stop, state the premise in one sentence, and challenge it before trying a third patch.
- **Fix root causes, not guards**: reproduce the failure and fix the underlying cause; a defensive guard that only hides a crash is not a fix.
- **Subtract before you add**: remove complexity before adding new code; do not bolt a new requirement onto an old shape when reshaping it cleanly is smaller.
- **Boundary discipline & pure core**: validate and parse untrusted data once at the boundary, trust typed values inside, and keep business logic in pure functions.
- **Idempotency & single-writer state**: design operations so retries and partial failures converge on the same state; do not share mutable state unnecessarily, and enforce one writer structurally when you must.
- **Pin before refactoring**: lock current behavior with a characterization test, change structure, then prove behavior did not change.
- **Test behavior, not implementation**: call code the way its caller does and assert caller-visible outcomes; if a test would still pass when every function returned nothing, throw it out.
- **ub-mode (manual / opt-in)**: `/ub-mode` (`.agents/skills/ub-mode`, vendored verbatim, MIT) is invoked manually—do not default to heavy TDD test suites on routine bug fixes. Its tools map to: **Crapper** → `code-quality-crap` (`test_reports/crap/crapper-*.txt`, `*-crap.json`); **Dryer** → `dry-{backend,ui,provider-mock}.txt`; **Mutator** → `api-mutation` (mutmut, `test_reports/mutation/survivors.md`) and `ui-mutation` (Stryker, `coverage/stryker/<shard>/mutation.json`). Run them on Woodpecker, not locally. CI keeps the softer repo-wide floor (`CRAP <= 30`, advisory `dryer 0.85`) for older code; `ub-mode`'s stricter `CRAP < 10` / `dryer 0.8` targets apply only when requested. Its "push to the main line" step means a PR here (`.agents/skills/pull-request-message`).

## Testing & Static Gates
- **Narrowest level first**: unit → integration → BDD, in the closest existing test file. Reserve BDD (`behave`, `playwright-bdd`) strictly for critical end-to-end user flows (`.agents/skills/backend-bdd-test-skill`, `.agents/skills/frontend-bdd-test-skill`).
- **Bug fixes & test signal**: proof is not a permanent test—commit a new permanent test only when it guards a realistic regression that types, lint, and existing tests miss (extend existing tables; fold bloated cases if `check_pr_size.py` flags test growth). Any PR that changes UI or user-visible behavior (all sizes) keeps before/after photo/video proof via `.agents/skills/verify-polyweb`; pure backend bugs can instead show concrete before/after unintended-behavior examples in the PR body or comment.
- **Guardrails**: never weaken an assertion or change a test to match wrong code. On contract changes, search unit/integration/BDD tests to update exact-shape assertions deliberately and assert removed fields are **absent**. Keep tests deterministic (fixed clocks, stub adapters, seeded data). Land the focused regression first; add sibling coverage only if warranted. Report failing-before/passing-after evidence and heavy CI pipeline numbers (`.agents/skills/pull-request-message`).
- **GitHub Actions vs Woodpecker CI**: `.github/workflows/pr-checks.yml` runs only fast, zero-install PR hygiene checks on every push (`check_pr_size.py` with `size:XS..XXL` labels and test-delta advisories, `check_agent_context_budget.py`, and a suppression audit). Run static gates locally and all full CI suites on Woodpecker CI (inner loop allows 1 offline integration file or 1 Behave feature with `--tags="not @live and not @latency"`). **When triggering/monitoring CI or downloading Gitea artifacts, read `.agents/skills/woodpecker-ci`** (always pass `workflow`).
- **Backend gates** (fix violations — never raise thresholds or add ignores): `uv run ruff format --check src tests scripts/ci scripts/crap_report.py`, `uv run ruff check src tests scripts/ci scripts/crap_report.py`, `uv run ty check`, `uv run python scripts/ci/check_file_length.py`, `uv run python scripts/ci/check_layer_boundaries.py`, and for mock edits `(cd polyweb-provider-mock && uv run ruff check . && uv run ruff format --check . && uv run ty check)`. Type policy and known parity gaps: `scripts/ci/README.md`. Package layering and the rules `check_layer_boundaries.py` enforces: `.agents/skills/backend-code-structure`.
- **UI gates** (desktop only — no mobile view): colocate unit tests in `polyweb-ui/src` as `<basename>.test.{ts,tsx}` (one canonical file, no suffix variants). Run `pnpm depcruise`, `pnpm knip`, `pnpm lint`, `pnpm typecheck`, and `pnpm build` in `polyweb-ui/`, plus `pnpm lint` and `pnpm typecheck` in `polyweb-landing/`. Never raise lint budgets or add `eslint-disable`. Unlinted layer boundaries: `.agents/skills/frontend-code-structure`.

## Multi-agent Workflow
- **Iterate narrowly**: subagents run only the unit test files covering their change; run Behave only when BDD changes or at final gates; batch review feedback into one handoff with exact failing test IDs.
- **Shipping & re-entry**: use `.agents/skills/ship-pr` for PR shipping/routing/rubric/cleanup and `.agents/skills/catch-up` when resuming or taking over a thread/PR.
- **CI-first builds & containers (shared VPS)**: prefer running builds (`pnpm build`, Docker image builds) and full test suites on Woodpecker CI (copying/downloading built artifacts as needed) instead of running parallel local builds or extra rootless Docker containers.
- **Memory admission & OOM reporting**: on the shared Linux host, `uv`/`pnpm` shims (`memgate`) serialize installs across users (`MemAvailable >= 2.5 GiB`), RAM-gate heavy compute (`MemAvailable >= 3.5 GiB`), and cap each heavy command (`MemoryHigh=3G`, `MemoryMax=4.5G`; agent slice `7G`/`9G`). `earlyoom` kills container workloads and build/test workers before agents. On exit `137` (`[memgate] OOM_KILLED`) or unexpected subagent termination, inspect `/run/memgate/oom-events.log`, report the OOM kill to the orchestrator/parent agent, and offload to Woodpecker CI rather than retrying the same heavy command locally.

## Worktrees, Ports & Local Stacks

| Workspace | Directory | `POLYWEB_MCP_PORT` | `POLYWEB_API_PORT` | `VITE_PORT` | `POLYWEB_PROVIDER_MOCK_PORT` |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Main** | `polyweb-mcp` | `8200` | `8201` | `5174` | `8202` |
| **WT N** (1–9) | `polyweb_wt_N` | `82N0` | `82N1` | `5174+N` | `82N2` |

- **Never hardcode ports**: launch servers (`uv run polyweb-api`, `uv run polyweb-mcp`, `pnpm dev`) so they read gitignored `.env` (`polyweb-landing/` reads `POLYWEB_LANDING_PORT`, default `5274`).

| Stack | Files / Project | Purpose & command |
| :--- | :--- | :--- |
| **pd** | `compose.yaml` (`polyweb`) | Deployed production stack, real providers. Deploy script only — **never from a worktree**. |
| **npd** | `+ docker/npd/*` (`polyweb-wtN-npd`) | Worktree bind-mounted, real providers/vault: `scripts/linux/stack.sh npd up\|down\|logs\|ps`. |
| **dev** | `+ docker/dev/*` (`polyweb-wtN-dev`) | As `npd`, but all providers hit `polyweb-provider-mock` with fake keys: `scripts/linux/stack.sh dev up\|down\|logs\|ps\|seed\|live\|cli <args>`. |

- **Docker & mock safety**: Windows uses `scripts\windows\stack.bat` (and `docker/test/Dockerfile` via `run_api_mutation_docker.bat`). Never run `docker compose` with `docker/` overlays by hand (missing `POLYWEB_STACK_PROJECT`); run `down` only on your own `-npd`/`-dev` project. Never put real keys in `polyweb-provider-mock` or `polyweb.mock-dev.db`; `POLYWEB_PROVIDER_MOCK_URL` is refused in prod and ignored in tests unless `POLYWEB_TEST_PROVIDER_MOCK=1`. Manual `uv` mock steps live in `polyweb-provider-mock/README.md`.
- **Worktrees**: create/remove with `scripts/{linux,windows}/{create,delete}_worktree.{sh,bat}`. `polyweb.db` is omitted unless `--copy-db` (tests must use fresh DBs).

## External Tools (Executor MCP)
The `executor` MCP server exposes `plane` and `woodpecker` — discover tools inside `execute` via `tools.search({ namespace, query })` and inspect input shapes via `tools.describe.tool({ path })`.
- **Task tracking (Plane)**: workspace `polyweb-mcp`, project `Polyweb MCP` (`POLYWEBMCP-<N>`). Keep task state, bug reports, acceptance notes, and PR links in Plane; do not add local markdown task trackers.
- **CI (Woodpecker)**: see `.agents/skills/woodpecker-ci`.
