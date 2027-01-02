---
name: woodpecker-ci
description: Use when triggering, monitoring, debugging, or cancelling Woodpecker CI pipelines, checking workflow quirks (api-unit, ui-quality, ui-bdd, api-latency, code-quality-crap, api-mutation, provider-mock, ui-bombadil, formal-tla), or downloading CI report archives from Gitea.
---

# Woodpecker CI & Gitea Artifacts

## Triggering and monitoring

- Accessed via the `woodpecker` namespace on the `executor` MCP server (`tools.search({ namespace: "woodpecker", query: "..." })` / `tools.describe.tool({ path })`).
- Push the branch to `origin` first — local-only branches cannot be triggered.
- **Always pass `workflow`**:
  ```js
  tools.woodpecker.org.agent.trigger_pipeline({ repo_id: 1, branch: "<branch>", workflow: "<name>" })
  ```
  `<name>` is a `.woodpecker/*.yaml` basename (e.g. `api-unit`, `api-latency`, `ui-quality`). **Omitting `workflow` runs ALL manual workflows**, including `api-live` (spends real provider credits) `api-mutation` and `ui-mutation` (long heavy runs).
- **Wave-1-first ordering (`code-quality-crap`, `formal-tla`):** both Wave-2 workflows declare top-level `optional: true` `depends_on` on their Wave-1 producers (`api-unit`, `api-integration`, `ui-quality`, `provider-mock` for `code-quality-crap`; `api-unit` for `formal-tla`), and IntelliCI enforces cross-pipeline holding and fail-fast cancellation on the same `(repo, sha)`. Still trigger PR suites in two waves so CRAP hits Gitea coverage caches (~1.5 min vs ~13 min) and unchanged `formal-tla` takes the `$0` skip lane:
  - **Wave 1 (parallel):** trigger every required suite from `check_required_ci.py --list` *except* `code-quality-crap` and `formal-tla`.
  - **Wave 2 (after Wave 1 passes):** trigger `code-quality-crap` with `variables: { CRAP_SCOPE: "<scope>" }` from `uv run python scripts/ci/check_required_ci.py --crap-scope --base origin/main` (e.g. `backend`, `ui`, or `backend,ui`) and, if required, `formal-tla`.
- **Same-SHA job deconfliction:** do not re-trigger an identical in-flight `(branch, sha, workflow)` — IntelliCI auto-deduplicates redundant pipelines. Pass `variables: { INTELLICI_FORCE_CI: "true" }` only when an explicit forced rerun is needed.
- Monitor with `get_pipeline`, inspect logs with `get_step_logs`, and stop with `cancel_pipeline`.

## Workflow behaviors and quirks

| Workflow | What it runs & key quirks |
| :--- | :--- |
| `api-unit` | Backend static gates (`ruff format --check`, `ruff check`, `ty check`, `check_file_length.py`, CI script tests) + unit tests + coverage. Keeps running after a lint failure and fails at the end (`test_reports/lint/summary.txt`). |
| `api-integration` | DB upgrade + integration suite (excludes `tests/integration/latency`). |
| `api-bdd` | Offline Behave suite (`not @live and not @latency`). |
| `api-latency` | Runs Behave `@latency` feature **before** `pytest tests/integration/latency` under `set -e` — pytest only runs if every Behave scenario passes. Gate: p95 added latency `< 150 ms` (reports also record mean/p90/p99; offline p50 is ~65–85 ms and varies by Spot worker). |
| `api-mutation` | mutmut (`[tool.mutmut]` in `pyproject.toml`) over `src/polyweb`, each mutant run with real pytest against the unit tests that cover it; integration tests are left out (about an hour of serial test time), so code only they reach counts as "no tests". mutmut gets 100 of the 115 step minutes and keeps its results when stopped. Reports land in `test_reports/mutation/` (`summary.md`, `summary.json`, `survivors.md` with each survivor's diff, `mutmut-baseline.json`; `scripts/ci/mutmut_report.py`). Incremental: the `fetch-baseline` step restores mutmut's state (`mutmut-stats.json` and `.meta` files, never mutated sources) from the newest earlier upload of the same branch, else of `main` (`scripts/ci/fetch_mutmut_baseline.py`), and mutmut retests only mutants of functions whose source or covering test files changed; the summary covers every mutant and names its baseline. An incremental score is not a full one: new functions reached only by existing tests count as "no tests", callers keep verdicts when a callee changes, and changes to `uv.lock`, `pyproject.toml`, `conftest.py` or non-test helper modules are not tracked. After such a change, and periodically on `main`, force a full run with `variables: { API_MUTATION_FULL: "true" }`. |
| `ui-mutation` | Stryker (`polyweb-ui/stryker.config.json`) over `polyweb-ui/src`, as a matrix of three heavy workflows (`SHARD`: `features-core`, `domains-shared`, `rest`; `scripts/ci/stryker-shard.mjs`) because all ~24k mutants take ~75 min. Shards run one after another (each needs the 64-vCPU budget). Reports land in `polyweb-ui/coverage/stryker/<shard>/` (`index.html`, `mutation.json`, `incremental.json`). Incremental: each shard's `fetch-baseline` step downloads its newest earlier report from Gitea (`scripts/ci/fetch_baseline.py`), and Stryker retests only mutants whose source or covering tests changed; after a dependency, Vitest config or test-helper change, force a full run with `variables: { UI_MUTATION_FULL: "true" }`. Source-text assertions read checked-in files under Stryker (`src/test/stryker-original-sources.ts`). No break threshold yet, so it reports the score without failing on it. |
| `provider-mock` | Runs `@live` Behave scenarios against `polyweb-provider-mock` (`dev-live`, zero provider spend). |
| `code-quality-crap` | Combines backend unit + integration LCOV, UI Vitest LCOV, and provider-mock pytest LCOV, gates CRAP ≤ 30 (`test_reports/crap/{backend,ui,provider-mock}-crap.{txt,json}`), and writes advisory `dryer` duplication reports (`test_reports/crap/dry-{backend,ui,provider-mock}.txt`). Incremental: `fetch-baseline` (`scripts/ci/fetch_crap_coverage.py`) reuses passing coverage from Gitea matching `CI_COMMIT_SHA` or `.git/index` `tree_hashes` (recorded in `test_reports/crap/coverage-sources.json`) and skips re-running those suites; force fresh runs with `variables: { CRAP_FULL: "true" }` or narrow scopes with `variables: { CRAP_SCOPE: "backend" }` (`backend`, `ui`, `provider-mock`, `all`, or comma-separated). Local `crapper`: **never** run default coverage mode (it runs tests and may install tools) — pass `--no-coverage` or `--use-existing-coverage`. Local `dryer`: `uv run --group dryer dryer --min-lines 10 --min-nodes 40 --threshold 0.85 <dir>`. |
| `ui-quality` | `depcruise`, `knip`, `eslint`, `tsc`, Vitest coverage, and production build in `polyweb-ui/`, plus `pnpm lint` and `pnpm typecheck` in `polyweb-landing/`. Keeps running after a lint failure and fails at the end (`test_reports/lint/ui-summary.txt`). |
| `ui-bdd` | Critical desktop `@smoke` Playwright-BDD scenarios (skips `@live` and `@mobile`). Runs parallel scenarios first, then `@serial` on 1 worker. Select other tags via manual variable: `variables: { PLAYWRIGHT_GREP: "@stub" }`. |
| `ui-bombadil` | Antithesis Bombadil UI property-based testing against the mock stack. |
| `formal-tla` | TLC model checks + mutant kills for `formal/tla/*/*.tla`. Declares `# intellici: skip-if-upstream-passed=api-unit scope=formal/**,.woodpecker/formal-tla.yaml` and `optional: true` `depends_on: api-unit`: once `api-unit` (`check_formal_drift.py`) passes on a commit whose `formal/**` and `.woodpecker/formal-tla.yaml` are unchanged since the last passing run, triggering `formal-tla` resolves in ~1s at `$0` via IntelliCI's `noop` lane while posting the normal green GitHub commit status required by `check_required_ci.py`. |
| `api-live` | Real-provider `@live` suite (CI has no provider secrets, so `@live` skips in CI unless configured; run sparingly locally per `backend-bdd-test-skill`). |

- **Time limit**: every CI job has a hard 60-minute cap (`exit 124` + `CI_TIME_LIMIT_EXCEEDED` banner).

## Downloading CI artifacts (Gitea)

Each workflow uploads `reports.zip` (step log + `test_reports/` + coverage reports) to Gitea as generic package `polyweb-<workflow>`, versioned `pipeline-<N>-r<reruns>-<ns>`:

```bash
python3 scripts/gitea_packages.py download polyweb-<workflow> <version> reports.zip
```

- Lands in `.gitea-packages/`.
- Always use `python3` (`python` is unavailable on this host).
- Other subcommands (`list`, `versions`, `files`, `get`) and `--owner` are documented via `python3 scripts/gitea_packages.py --help`.
