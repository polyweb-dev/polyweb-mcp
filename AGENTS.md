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
- **Test behavior, not implementation**: tests should call code the way its caller does and assert caller-visible outcomes; if a test would still pass when every function returned nothing, throw it out.

## Testing Strategy
- **Pick the narrowest level that catches the behavior**: unit, then integration, then BDD. Use the closest existing test file for that code path before you create a new one.
- **Unit Tests**: Use unit tests to lock down code behavior. They should be fast, isolated, and exercise domain models, calculations, components, and functions directly with proper mocking of external dependencies.
- **Integration Tests**: Use integration tests to verify functionality through the layers, validating critical paths, cross-module communication, real database interactions, migrations, APIs, and edge cases.
- **BDD Tests**: Do not always default or revert to BDD tests. Reserve BDD tests (`behave` on backend, `playwright-bdd` on frontend) strictly for end-to-end flows and scenarios critical to core functionality and user value. Do not write BDD tests for every obscure detail, minor permutation, or edge case. See `.agents/skills/backend-bdd-test-skill` and `.agents/skills/frontend-bdd-test-skill`.

### Bug fixes: regression test first, when it is cheap
When a bug has a clear, cheap test path, make the broken behavior executable before you change production code:
1. **Understand the bug**: intended behavior, current behavior, affected path, smallest reproduction.
2. **Write the smallest focused test** that would have caught it. It encodes intended behavior, not the current implementation.
3. **Run it before the fix** and confirm it fails *for the intended reason* (the assertion about the bug, not an import error, an undefined step, or a missing key). If it passes or fails for another reason, fix the test first.
4. **Make the smallest production fix** that keeps nearby contracts, then rerun the test and confirm it passes.

Skip the new test when it would need broad harness setup, brittle mocks, production-only state, vague reproduction steps, or large unrelated fixture churn. Use the closest useful check instead (a targeted script, a reproduction command, browser automation, a log assertion) and say so. **Prefer no new test over a bad test**: one that mostly tests mocks, encodes implementation details, depends on timing or global state, or needs expensive infrastructure for a small fix.

### Test guardrails
- Never change a test only to match a wrong implementation. Do not weaken an assertion unless the intended behavior really changed, and state why.
- **Contract changes are deliberate test changes.** When a response model or field changes (added, renamed, removed), search unit, integration, and BDD tests and steps for the field name and update exact-shape assertions on purpose. Assert that a removed field is absent, not only that new fields exist.
- Make flaky behavior deterministic (fixed clocks, stub adapters, seeded data) and say what signal the test locks down.
- Land the focused regression test first; add sibling coverage only after that, if the bug shows a wider class of failures.

### Reporting test evidence
Report evidence, not only the outcome:
- The failing-before test (or check) and the failure it produced.
- The passing-after run and nearby validation, with CI pipeline numbers for suites that ran on Woodpecker.
- If a failing-before run was not possible, why, and which check you used instead.

## Multi-agent workflow efficiency
These rules for the orchestrator that are distilled from prior agent runs. Following them can save hours: most of the lost time came from strictly sequential agent runs and repeated full-suite runs.
- **Test narrowly while iterating.** Agents run only the test files that cover their change. Run the full `tests/unit tests/integration` suite at most once per agent round. Do not run a baseline full suite unless a regression comparison needs one.
- **Run Behave only when it matters.** Run it when BDD features or steps change, or at the final gate. Leave out the `@latency` scenarios in routine runs: `uv run --no-sync behave --tags="not @live and not @latency"`. Passing `--tags` replaces the default `not @live`, so keep it in the expression. Run them only when the request path changes and at the card's latency gate.
- **Batch feedback.** Review a whole agent round, then send all defects and rulings in one handoff. Ask agents for exact failing test IDs so the next round can run only those tests first.

### Subagent model choice
The orchestrator picks the model and reasoning effort for each subagent by the kind of work. Always set the effort option explicitly (`codex`: `reasoningEffort`, `claudeAgent`: `effort`, `antigravity`: `thought_level`): the Codex models below default to a lower effort.

| Model (effort) | Provider / Model ID | Use it for |
| :--- | :--- | :--- |
| **Codex GPT 6 Luna** (high) | `codex` / `gpt-6-luna` | Exploring the codebase and simple research: tracing code paths, looking things up on the web, and small tasks that mean reading a lot and summarizing. Also for tracking bulk CI runs. |
| **Claude Haiku 5.5** (high) | `claudeAgent` / `claude-haiku-5-5` | Fallback for GPT 6 Luna only, when Luna is unavailable because of quota limits. |
| **Claude Opus 5.5** (medium) | `claudeAgent` / `claude-opus-5-5` | **The workhorse.** Well-planned, scoped implementation; code change review; UI review; most medium-difficulty bugs. |
| **Claude Opus 5.5** (high) | `claudeAgent` / `claude-opus-5-5` | Planning and orchestration; identifying and fixing hard bugs. |
| **Codex GPT 6.2 Sol** (high) | `codex` / `gpt-6.2-sol` | The nitpicker for hard bugs Opus cannot find. Not needed for most bugs. It identifies and explains the bug; Opus fixes it. It can flag minor issues that do not affect the actual feature, so weigh its findings before acting on them. |
| **Codex GPT 6.1 Terra** (high) | `codex` / `gpt-6.1-terra` | Use it for computer use. Ask it to use the app like a real user, giving descriptions from the feature map and it will test like a real user. |
| **Antigravity Gemini 4 Neon** (high) | `antigravity` / `gemini-4-neon` | Use it for the hardest bugs and all ML & AI related tasks as it's better than Opus. Use it also for reviews when you are unsure of another model's code. |

## Cloud test runs (Woodpecker CI)

- **Local vs cloud**: run **unit tests locally**. All other suites (integration, BDD, latency, live, mutation) must run on Woodpecker CI — they execute on autoscaled GCP Spot workers so the VPS stays free. One exception for the inner loop: you may run a single offline file locally (one integration test file, or one Behave feature with `--tags="not @live and not @latency"`) to see a regression test fail and then pass. Full suites still run on CI.
- **Triggering**: the `executor` MCP server exposes a `woodpecker` integration. Discover tools inside `execute` with `tools.search({ namespace: "woodpecker", query: "..." })` and inspect shapes via `tools.describe.tool({ path })` before calling.
- **Single workflow**: `tools.woodpecker.org.agent.trigger_pipeline({ repo_id: 1, branch: "<branch>", workflow: "<name>" })` where `<name>` is a `.woodpecker/*.yaml` basename (e.g. `api-latency`). Omitting `workflow` runs ALL manual workflows — expensive (live provider calls, long mutation runs).
- **UI workflows**: `ui-quality` runs dependency checks, lint, type checks, unit tests, and the production build. `ui-bdd` runs the critical desktop smoke Playwright-BDD scenarios; it does not run `@live` or `@mobile`. To select other scenarios, pass the manual variable `PLAYWRIGHT_GREP`: `trigger_pipeline({ repo_id: 1, branch: "<branch>", workflow: "ui-bdd", variables: { PLAYWRIGHT_GREP: "@stub" } })`.
- **UI BDD workers**: stubbed scenarios run fully parallel. CI sets `PLAYWRIGHT_WORKERS` (default: the smaller of 12 and the core count, in `scripts/ci/run-ui-bdd.sh`). Local runs default to 1 worker because the dev host is slow. Tag a scenario `@serial` when it relies on fixed delays, held responses or late responses. CI runs `@serial` scenarios in a second Playwright invocation on one worker, after the parallel pass, so they run with no other worker. A new scenario must not depend on state left by another scenario.
- The branch must be **pushed to origin**; local-only branches cannot be triggered. Monitor with `get_pipeline`, debug with `get_step_logs`, stop with `cancel_pipeline`.
- **Backend static gates (CI `api-unit`)**: run locally before pushing: `uv run ruff format --check src tests scripts/ci scripts/crap_report.py`, `uv run ruff check src tests scripts/ci scripts/crap_report.py` (McCabe `C901` ≤ 10), `uv run mypy` (strict), `uv run python scripts/ci/check_file_length.py` (≤ 1000 lines per production module), and for mock edits `(cd polyweb-provider-mock && uv run ruff check . && uv run ruff format --check . && uv run mypy src)`. Fix violations — never raise a threshold or add a per-file ignore. Unlinted package boundaries live in `.agents/skills/backend-code-structure`.
- **CRAP & duplication (CI `code-quality-crap`)**: gates CRAP ≤ 30 (`test_reports/crap/{backend,ui}-crap.{txt,json}`) and writes advisory `dryer` reports (`test_reports/crap/dry-{backend,ui}.txt`; local: `uv run --group dryer dryer --min-lines 10 --min-nodes 40 --threshold 0.85 <dir>`). Never run `crapper` in default coverage mode locally (it runs test suites and may install tools); pass `--no-coverage` or `--use-existing-coverage`.
- **CI failure & timeout behavior**: `api-unit` and `ui-quality` keep running tests, coverage, and builds after a lint failure and fail at the end (`test_reports/lint/summary.txt`, `ui-summary.txt`). Every CI job has a hard 60-minute cap (`exit 124` + `CI_TIME_LIMIT_EXCEEDED`).
- **Mutation (CI `api-mutation`)**: `pytest-gremlins` over `src/polyweb` on unit/integration tests (never Behave); reports land in `coverage/gremlins/`.
- **Artifacts**: each workflow uploads `reports.zip` (log + `test_reports/`) to Gitea as generic package `polyweb-<workflow>` versioned `pipeline-<N>-r<reruns>-<ns>`. Download with `python3 scripts/gitea_packages.py download <pkg> <version> reports.zip` (`list`/`versions`/`files`/`get` via `--help`; lands in `.gitea-packages/`; `python` is unavailable — use `python3`).
- **Live suite**: CI has no provider secrets, so `@live` scenarios skip there. Run them locally and sparingly (they spend API credits): `POLYWEB_RUN_LIVE=1 uv run --no-sync --env-file .env behave --tags="@live"`. The harness reads keys from the process env only. Tinyfish reads `POLYWEB_TINYFISH_API_KEY` (legacy `TINYFISH_API_KEY` also accepted); blank values count as absent. Keyless Keenable scenarios always run without a key; keyed ones need `POLYWEB_KEENABLE_API_KEY`.
- **api-latency step order**: the workflow runs the Behave latency feature before `pytest tests/integration/latency` under `set -e`, so the pytest gate only runs when every Behave scenario passes. The gate is p95 added latency under 150 ms; reports also record mean, p90, and p99. Offline added latency on CI is about 65–85 ms p50 and varies by spot agent.

## UI unit tests & static gates
- We only support desktop view, not the mobile view.
- Lint budgets (`complexity` ≤ 10, `max-lines` 500, `max-depth` 4, `max-params` 4, `react-hooks`) are ESLint errors in `polyweb-ui` and `polyweb-landing`; fix the code, never raise a budget or add `eslint-disable`. Dependency Cruiser (cycles, unresolved imports), Knip (dead code), and `tsc` are gated in `ui-quality` (reports in `test_reports/lint/`). No CI workflow runs `polyweb-landing` yet, so run `pnpm lint` in `polyweb-landing/` locally when editing it. Non-linted layer boundaries live in `.agents/skills/frontend-code-structure`.
- In `polyweb-ui/src`, colocate each unit/component test with its source as `<basename>.test.ts` or `<basename>.test.tsx`; keep one canonical test file per source and never add suffix variants.
- When consolidating historical suites, keep each origin traceable as `describe("<old filename>", ...)` and preserve test titles, bodies, and assertions.
- Keep shared fixtures/helpers shared; deduplicate imports and change paths only when relocation requires it.
- Preserve the before/after Vitest case count, then run `pnpm depcruise`, `pnpm knip`, `pnpm lint`, `pnpm typecheck`, and `pnpm build` with zero new findings.

## Worktree Port Allocations

Each workspace/worktree has fixed, isolated ports defined in its root `.env` to prevent port collisions between concurrently running agents:

| Workspace | Worktree Directory | MCP Server (`POLYWEB_MCP_PORT`) | Backend API (`POLYWEB_API_PORT`) | UI Dev (`VITE_PORT`) | Provider mock (`POLYWEB_PROVIDER_MOCK_PORT`) |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Main** | `polyweb-mcp` | `8200` | `8201` | `5174` | `8202` |
| **WT 1** | `polyweb_wt_1` | `8210` | `8211` | `5175` | `8212` |
| **WT 2** | `polyweb_wt_2` | `8220` | `8221` | `5176` | `8222` |
| **WT 3** | `polyweb_wt_3` | `8230` | `8231` | `5177` | `8232` |
| **WT 4** | `polyweb_wt_4` | `8240` | `8241` | `5178` | `8242` |
| **WT N** (1-9) | `polyweb_wt_N` | `82N0` | `82N1` | `5174+N` | `82N2` |

- **Why 82xx**: the dev host already uses 8000/8001 (other services), 8080, 8090, 8100/8101 (the production Polyweb stack), 9000 and 9090, so local development keeps to 8200-8291. The application defaults (8000/8001 in code, Compose and docs) are for end users and are unchanged.
- **Zero hardcoding**: Always launch servers without hardcoded ports (e.g. `uv run polyweb-api`, `uv run polyweb-mcp`, `pnpm dev`). They automatically read from the local `.env`.
- **Landing app** (`polyweb-landing/`): the marketing site's Vite dev server reads `POLYWEB_LANDING_PORT` from the root `.env` and defaults to `5274` when unset.
- **Zero merge conflicts**: Port configurations live in the local `.env` (gitignored), keeping committed files identical across all branches.

### Environments: pd, npd, dev

| Name | Files | What it is | How to run |
|------|-------|------------|------------|
| **pd** | `compose.yaml`, `Dockerfile` (root) | The deployed stack, Compose project `polyweb`: source baked into the image, real providers, `POLYWEB_ENVIRONMENT=production`. | The deploy script only. Never from a worktree. |
| **npd** | `compose.yaml` + `docker/npd/compose.yaml`, `docker/npd/Dockerfile` | Worktree source bind-mounted, real providers, keys in this project's own vault. Project `polyweb-wtN-npd`. | `scripts/linux/stack.sh npd up\|down\|logs\|ps` |
| **dev** | npd + `docker/dev/compose.yaml` | As npd, but every provider call goes to the provider mock with fake keys. Project `polyweb-wtN-dev`. | `scripts/linux/stack.sh dev up\|down\|logs\|ps\|seed\|cli <polyweb-mock args>` |

Windows: `scripts\windows\stack.bat` takes the same arguments. Both stacks bind the worktree ports on `127.0.0.1`. Never run `docker compose` with a `docker/` overlay by hand: `compose.yaml` names the pd `polyweb` project, so the overlays refuse to render without the script's `POLYWEB_STACK_PROJECT`. Run `down` only for your own `-npd`/`-dev` project. `docker/test/Dockerfile` is the Windows mutation-test image (`scripts\windows\run_gremlin_mutation_docker.bat`).

Test runs: **live** is the `@live` Behave scenarios against the real providers (Woodpecker `api-live`, spends credits). **dev-live** is the same scenarios answered by the mock: `scripts/linux/stack.sh dev live` locally, and the `provider-mock` Woodpecker workflow in CI.

### Provider mock dev environment

`polyweb-provider-mock/` is a development-only server that answers as every provider (Exa, Tavily, Firecrawl, Parallel, You.com, Brave, Keenable, Tinyfish), with fake keys, credits and fault scenarios. Use it to run the app or the `@live` suites without real keys or provider cost. Its README (section "Run Polyweb against the mock") has the full steps.
- **Docker**: the dev stack above (`scripts/linux/stack.sh dev up`).
- **uv**: start the mock on `POLYWEB_PROVIDER_MOCK_PORT`, then `uv run python scripts/seed_dev.py --keys-from-mock http://127.0.0.1:<port>`, then start the API and MCP with `POLYWEB_DB=polyweb.mock-dev.db` and `POLYWEB_PROVIDER_MOCK_URL=http://127.0.0.1:<port>`.
- **dev-live (live suite against the mock)**: `scripts/linux/stack.sh dev live [behave args]` starts the dev mock and runs the scenarios on the host. By hand: export the keys from `polyweb-mock export-keys`, plus `POLYWEB_PROVIDER_MOCK_URL`, `POLYWEB_TEST_PROVIDER_MOCK=1` and `POLYWEB_RUN_LIVE=1`, then run `uv run --no-sync behave --tags="@live and not @latency"`. CI runs the same in the manual `provider-mock` workflow.
- **Safety**: `POLYWEB_PROVIDER_MOCK_URL` is refused in production. Tests ignore it unless `POLYWEB_TEST_PROVIDER_MOCK=1` is set. Never put real keys into the mock or into `polyweb.mock-dev.db`.

### Creating worktrees

- Windows: `scripts\windows\create_worktree.bat projects/p04-usage-trace-writers polyweb_wt_1 backend --base main`
- Linux/macOS: `scripts/linux/create_worktree.sh projects/p04-usage-trace-writers polyweb_wt_1 backend --base main` (same arguments and options)
- Ports are set from `--slot N` or the `polyweb_wt_N` folder name; new branches start from `--base` (default `main`).
- The live `polyweb.db` is not copied unless `--copy-db` (it holds provider credentials; tests must use fresh databases).
- Remove worktrees with `scripts\windows\delete_worktree.bat <branch>` or `scripts/linux/delete_worktree.sh <branch>`.


## Task Tracking (Plane MCP)

This project uses **Plane** for task and issue tracking, accessed via the `plane` integration on the `executor` MCP server.

- Discover tools inside `execute` with `tools.search({ namespace: "plane", query: "..." })` and inspect input shapes via `tools.describe.tool({ path })` before calling.
- Workspace: `polyweb-mcp` · Project: `Polyweb MCP` (work items are identified as `POLYWEBMCP-<N>`).
- Keep task state, bug reports, acceptance notes, and PR links in Plane; do not add local markdown task trackers.
