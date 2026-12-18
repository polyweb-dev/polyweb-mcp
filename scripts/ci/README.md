# CI artifacts in Gitea

The manual backend and UI workflows publish report ZIP files to the Gitea Generic Package Registry.
The source repository remains on GitHub. Woodpecker still uses GitHub.
No artifact service or Git repository in Gitea is necessary.

## Contents

Each ZIP contains `ci-metadata.json` and the available report files.
The metadata includes the workflow, pipeline number, commit, branch, workflow status, and
`.git/index` content fingerprints (`tree_hashes` for `ui`, `backend`, and `provider_mock`).
The archive contains files from `coverage/backend`, `test_reports`, and the UI report
directories (including `polyweb-ui/coverage/lcov.info`), plus that workflow's log.
Backend mutation reports are `test_reports/mutation/summary.md`, `summary.json` and
`survivors.md` (`mutmut_report.py`); mutmut's working copy, `mutants/`, is never uploaded.
`test_reports/mutation/mutmut-baseline.json` holds mutmut's state for the next run:
`mutants/mutmut-stats.json` and every `mutants/**/*.py.meta`, never mutated sources
(`mutmut_baseline.py`).
The uploader excludes caches, database files, environment files, hidden paths, and symbolic links.
The one database exception is `coverage/backend/<suite>/coverage.sqlite`. The uploader admits it
only when its tables match the coverage.py data schema.

## Backend coverage

`api-unit` and `api-integration` run pytest through `scripts/ci/backend_coverage.py`.
It sets `COVERAGE_PROCESS_START`, so coverage.py starts in every Python process the tests create:
pytest, the xdist workers, and CLI or server subprocesses that inherit the environment.
Settings live in `scripts/ci/coverage.toml`: branch coverage of the `polyweb` package,
with repository-relative paths.

The settings pin `core = "ctrace"` and track greenlets as well as threads
(`concurrency = ["greenlet", "thread"]`). SQLAlchemy's async session switches greenlets on
every `await`. Without greenlet tracking, `CTracer` shares one shadow frame stack per OS
thread, which corrupts measurement in both directions: it drops genuinely executed post-await
lines (inflating CRAP for tested async code) and leaks line numbers from `asyncio`/`sqlalchemy`
frames into `polyweb` files (recording phantom hits in uncalled functions and out-of-range
arcs). With `core = "ctrace"` and `concurrency = ["greenlet", "thread"]`, executed lines match
CPython 3.12's `sys.monitoring` (`core = "sysmon"`) exactly (0 missed lines, 0 phantom lines,
0 out-of-range arcs) while retaining branch coverage (`sysmon` lacks branch support on Python
3.12, and `pytrace` does not support greenlets). Do not union a thread-only run with a
greenlet run: that re-injects thread-only phantom hits while doubling integration runtime.

Reports land in `coverage/backend/unit/` or `coverage/backend/integration/`. The whole
`coverage/` tree is gitignored. The helper writes them after test failures too, and the
integration time bound applies to pytest only, so a timeout still leaves reports.
Each suite directory holds:

| File | Use |
| :--- | :--- |
| `coverage.sqlite` | Raw coverage.py data, for combining suites or pipelines |
| `coverage.lcov` | LCOV for this suite |
| `coverage.xml` | Cobertura XML |
| `coverage.json` | coverage.py JSON |
| `summary.txt` | Text report with missing lines |

HTML coverage trees (`html/` for Python and `html`/`lcov-report/` for Vitest) are omitted:
agents and CRAP read the machine-readable reports, and skipping per-file HTML keeps archives
compact and well below the uploader's file-count cap.

To combine suites, extract the unit and integration ZIPs into separate folders and run:

```bash
uv run --no-sync python scripts/ci/backend_coverage.py combine combined \
  .gitea-packages/unit .gitea-packages/integration
uv run --group crapper crapper --use-existing-coverage src/polyweb
```

`combine` takes `coverage.sqlite` files or folders that contain them. It writes the same
reports to `coverage/backend/combined/` and copies its LCOV to `coverage/backend/lcov.info`.
Crapper reads every `coverage/**/lcov.info` but keeps a single record per source file
rather than summing them. That is why per-suite reports use the name `coverage.lcov` and
only the combined file is `lcov.info`. Crapper writes `.metrics/crap.edn`, which is also ignored.

The uploader limits each ZIP to 256 MiB and 2000 source files.
It also limits the total source size to 256 MiB.

An upload failure fails its step. It does not hide an earlier test failure.
The upload step runs after success or failure. It can publish metadata after an early setup failure.
A forced worker shutdown or Spot preemption can prevent the upload step from completion.

## Lint gates

`api-unit` and `ui-quality` run every static check before and beside the tests. Each check
runs even when an earlier one fails, so unit test results, coverage, and (for the UI) the
build are always produced and uploaded. The step fails at the end when any check failed and
lists them in `test_reports/lint/summary.txt` (`ui-summary.txt` for the UI). The thresholds
flag existing code too; fix violations in their own PRs, do not raise a threshold.

| Workflow | Check | Output in `test_reports/lint/` |
| :--- | :--- | :--- |
| `api-unit` | `ruff format --check src tests scripts/ci scripts/crap_report.py` | `ruff-format.txt` |
| `api-unit` | `ruff check` (same paths; McCabe `C901` max 10, only `tests/**` and Alembic migrations exempt) | `ruff-check.txt`, `ruff-check.json` |
| `api-unit` | `ty check src` and `ty check` for the four CI scripts | `ty.txt`, `ty-ci-scripts.txt` |
| `api-unit` | `check_file_length.py` (3000 lines per production module) | `python-file-lengths.txt`, `python-file-lengths.json` |
| `api-unit` | `check_layer_boundaries.py` (package import rules for `polyweb` and `polyweb_provider_mock`) | `python-layer-boundaries.txt`, `python-layer-boundaries.json` |
| `api-unit` | `check_pr_size.py` (500-line cap on development code diff vs `PR_SIZE_BASE`, skipped on `main`) | `pr-size.txt`, `pr-size.json` |
| `provider-mock` | `check_layer_boundaries.py --package polyweb_provider_mock` | `python-layer-boundaries-provider-mock.txt`, `python-layer-boundaries-provider-mock.json` |
| `api-unit` | `unittest` of `scripts/ci/test_*.py` | `ci-script-tests.txt` |
| `ui-quality` | `pnpm depcruise`, `pnpm knip` | `ui-depcruise.txt`, `ui-knip.txt` |
| `ui-quality` | `pnpm lint` (all quality rules `error`; `complexity` max 10, `max-lines` max 500) | `ui-eslint.txt` |
| `ui-quality` | `pnpm typecheck`, `pnpm typecheck:e2e`, and `polyweb-landing/` `pnpm lint` + `pnpm typecheck` | `ui-typecheck.txt`, `ui-typecheck-e2e.txt`, `landing-eslint.txt`, `landing-typecheck.txt` |

`provider-mock` runs the mock import-boundary check, then Ruff (McCabe max 10) and ty for
`polyweb-provider-mock` in its own step; there a failed check stops the step. `polyweb-landing`
ESLint (`complexity` and `max-lines` budgets) and TypeScript checks run in `.woodpecker/ui-quality.yaml`.

### Python type policy

Both Python packages pin ty to version 1.0.0. Each `pyproject.toml` sets the Python target to 3.12.
The root scope contains `src` and seven CI scripts: `upload_gitea.py`, `fetch_crap_coverage.py`, `backend_coverage.py`, `check_file_length.py`, `check_layer_boundaries.py`, `check_pr_size.py`, and `check_agent_context_budget.py`.
The mock scope contains its `src` directory. Tests remain outside the strict type scope.

ty checks generic arguments, dynamic decorator returns, possibly unresolved references, and returns that contain `Any` or `Unknown`.
Strict equality semantics also apply. Warnings fail the command, as do unused or blanket ty suppression comments.
Ruff requires parameter and return annotations in production code and the CI scripts.
Explicit `Any` remains permitted.

The two tools do not provide identical checks. ty has no direct equivalent for mypy's `no-untyped-call`, `import-untyped`, or implicit-reexport checks.
ty is the sole Python type checker. The project no longer includes mypy dependencies, configuration, or suppression comments.

Each ty suppression names one rule at the affected line.
Additional suppressions cover reviewed SDK, ASGI, ORM, and inference limitations. No rule is disabled for an entire production file.

### File length

`check_file_length.py` counts physical lines (blank lines and comments included, a last
line without a newline counts) in every `*.py` file under `src/polyweb` and
`polyweb-provider-mock/src`. It skips `src/polyweb/persistence/migrations/**` and test
trees, uses only the standard library, visits files in sorted order, and sorts violations
by line count (descending), then path.

```bash
uv run --no-sync python scripts/ci/check_file_length.py
uv run --no-sync python scripts/ci/check_file_length.py --max-lines 800 src/polyweb/services
uv run --no-sync python scripts/ci/check_file_length.py --exclude 'src/polyweb/adapters/*' \
  --json-out test_reports/lint/python-file-lengths.json
```

`--root` sets the repository root that paths and `--exclude` patterns are relative to;
`--exclude` takes an `fnmatch` pattern on the repository-relative POSIX path and may repeat.
The JSON report has `max_lines`, `files_checked`, `violation_count`, and `violations`
(`path`, `lines`, `excess`). Exit status: 0 clean, 1 at least one violation, 2 usage error.

### PR size, labels & test-delta advisory

`check_pr_size.py` checks `git diff --numstat --find-renames --ignore-all-space --ignore-blank-lines <base>...<head>`
and enforces a 500-line cap (`added + deleted`) on development code changes only. Tests (`tests/**`,
`*/tests/**`, `polyweb-ui/src/test/**`, `formal/**`, `*.test.*`, `*.spec.*`, `test_*.py`,
`*.feature`), docs (`polyweb-docs/**`, `docs/**`, `*.md`, `*.mdx`, legal notices, agent skills),
and generated/binary files (`uv.lock`, `pnpm-lock.yaml`, snapshots, binaries) are reported in
their own buckets and excluded from the cap. It also assigns a `size:XS..XXL` label (`XS <10`,
`S <30`, `M <100`, `L <500`, `XL <1000`, `XXL >=1000`) and emits a non-blocking test-growth
advisory (`--warn-test-lines 300`, `--warn-test-cases 10`) when a PR substantially expands the test
suite. It runs automatically on every PR in `.github/workflows/pr-checks.yml` (diffing against the
PR's actual base SHA, syncing `size:*` labels, posting/updating a sticky `<!-- polyweb-test-delta -->`
comment, and honoring the `size-override` label) as well as inside `.woodpecker/api-unit.yaml`
(skipping `main`; override base with `PR_SIZE_BASE` and allow large diffs with `PR_SIZE_ALLOW_LARGE=1`).

```bash
uv run --no-sync python scripts/ci/check_pr_size.py --base origin/main --head HEAD
```

Exit status: 0 within limit (or `--allow-large`), 1 over limit, 2 usage or git error.

### Agent context budget

`check_agent_context_budget.py` hard-gates byte sizes for always-loaded context (`AGENTS.md`,
`GEMINI.md`, `.claude/CLAUDE.md`, `always_loaded_bytes`, and the YAML frontmatter headers of
`.agents/skills/*/SKILL.md` in `skills_frontmatter_bytes`) against
`scripts/ci/agent_context_budget.json`. Full on-demand skill bodies (`skills_total_bytes` and
`skills_count`—including maintained `verify-polyweb` / `verify-polyweb-formal` skills and vendored
expert skills such as `ub-mode` and `pstack`) are recorded as pass-through metrics and never fail
sync or growth checks. `.github/workflows/pr-checks.yml` fails if any gated metric is out of sync
or grew over the PR base without the `agent-context-increase` label (`--allow-increase`). Refresh
intentionally with:

```bash
uv run --no-sync python scripts/ci/check_agent_context_budget.py --update
```

### Layer boundaries

`check_layer_boundaries.py` parses every `*.py` file under `src/polyweb` (without
`src/polyweb/persistence/migrations/**`) and `polyweb-provider-mock/src/polyweb_provider_mock`
with `ast` and checks each import against the package's policy. It counts module-level,
function-local, `TYPE_CHECKING`, and relative imports, and `import_module("...")` calls with a
literal name. `from pkg import name` targets the submodule when `name` is one. It uses only the
standard library, executes no imports, visits files in sorted order, and sorts violations by
path, line, target, then rule.

`polyweb` ranks: transport (`routers`, `mcp`, `cli`) 3, `services` 2, data and I/O
(`adapters`, `persistence`, `infrastructure`) 1, foundations (`models`, `configuration`, and
the package root `polyweb/__init__.py`) 0.

| Rule | Package | Forbids |
| :--- | :--- | :--- |
| `package-isolation` | both | `polyweb` importing `polyweb_provider_mock`, or the reverse |
| `downward-only` | `polyweb` | importing a higher-ranked layer |
| `transport-isolation` | `polyweb` | `routers`, `mcp`, and `cli` importing each other |
| `pure-models` | `polyweb` | `models` or the package root importing anything except `models` |
| `vendor-isolation` | `polyweb` | `adapters` and `persistence` importing each other; `infrastructure` importing `adapters` |
| `mock-foundations` | mock | `models`, `settings`, `windows`, `content`, `corpus`, `db`, `access`, `faults` importing `store`, `pipeline`, `scenarios`, `providers`, `openrouter_jev`, `admin`, `app`, `server`, or `cli` |
| `plugin-isolation` | mock | `providers/` importing `app`, `admin`, `server`, `cli`, `pipeline`, `scenarios`, or `openrouter_jev`, or a named plugin other than itself (`base`, `_exa_firecrawl_common`, `_parallel_account`, and the `providers` package root are shared) |
| `unlayered-package` | both | a top-level subpackage or module with no layer in the script, and imports of one |

Same-layer imports not listed are allowed (for example `infrastructure` to `persistence`,
`adapters` to `infrastructure`, `configuration` to `models`). A lower layer that needs a name
from a higher one gets the name moved down, with a `name as name` re-export left in the old
module for existing callers.

```bash
uv run --no-sync python scripts/ci/check_layer_boundaries.py
uv run --no-sync python scripts/ci/check_layer_boundaries.py --package polyweb_provider_mock
uv run --no-sync python scripts/ci/check_layer_boundaries.py --package polyweb \
  --exclude 'src/polyweb/generated/*' --json-out test_reports/lint/python-layer-boundaries.json
```

`--package` (`polyweb` or `polyweb_provider_mock`) may repeat; the default checks both.
`--root` and `--exclude` work as in `check_file_length.py`. Each text line reads
`path:line: rule: source imports target`. The JSON report has `packages`, `rules`,
`files_checked`, `violation_count`, and `violations` (`path`, `line`, `source`, `target`,
`rule`; `target` is empty for a module with no layer). Exit status: 0 clean, 1 at least one
violation, 2 usage error (missing package folder, unparsable file).

## CRAP scores

`code-quality-crap` is a manual workflow (`size: standard`, GCP) that scores every function
with CRAP = CC² × (1 − coverage)³ + CC through [crapper](https://github.com/unclebob/crapper),
pinned in the `crapper` dependency group. Crapper scores Python and TypeScript/TSX/JavaScript,
so the workflow reports the backend, the UI, and the provider mock:

1. `fetch-baseline` runs `scripts/ci/fetch_crap_coverage.py` to reuse passing coverage artifacts
   from Gitea (`polyweb-api-unit`, `polyweb-api-integration`, `polyweb-ui-quality`,
   `polyweb-provider-mock`, or earlier `polyweb-code-quality-crap` uploads) when an upload
   matches either the exact `CI_COMMIT_SHA` or the same `.git/index` content fingerprint
   (`tree_hashes` in `ci-metadata.json`). It records provenance in
   `test_reports/crap/coverage-sources.json` and always exits 0, falling back to fresh test
   runs for any suite without a valid passing match. Pass `CRAP_FULL=true` to bypass all reuse
   and force fresh test runs; pass `CRAP_SCOPE=backend|ui|provider-mock|all` (or a
   comma-separated subset) to score only selected packages.
2. `ui-coverage` (Node 24) skips immediately when `ui` is outside `CRAP_SCOPE` or
   `polyweb-ui/coverage/lcov.info` was already restored by `fetch-baseline`; otherwise it runs
   `pnpm test:coverage --coverage.reportOnFailure=true`, writing `polyweb-ui/coverage/lcov.info`.
   Its log is `test_reports/crap/ui-coverage.log`.
3. `crap-report` installs git (uv needs it to fetch crapper and dryer), runs `uv sync --frozen --group crapper --group dryer`,
   skips any enabled test suite whose coverage file was already restored (running missing suites
   with the same commands and bounds as `api-unit`, `api-integration`, and `provider-mock`),
   combines backend unit and integration coverage with `backend_coverage.py combine combined`,
   and runs `crapper --use-existing-coverage` + `scripts/crap_report.py --threshold 30 --check --json-out ...`
   plus advisory [dryer](https://github.com/unclebob/dryer) duplication scans
   (`--min-lines 10 --min-nodes 40 --threshold 0.85`) for each enabled scope; dryer never fails
   the workflow. Its log is `code-quality-crap.log`.

Every enabled stage runs even if an earlier one failed. The step fails when a stage failed or any
function scores above 30. If the UI or provider-mock LCOV file is missing for an enabled scope,
that report is skipped (every function would otherwise score 0% coverage) and the step fails.

| File in `test_reports/crap/` | Contents |
| :--- | :--- |
| `coverage-sources.json` | Provenance of each suite (`reused` package/version/match vs `fresh` reason or `skipped`) |
| `crapper-backend.txt`, `crapper-ui.txt`, `crapper-provider-mock.txt` | Crapper's full table, worst first |
| `backend-crap.txt`, `ui-crap.txt`, `provider-mock-crap.txt` | Functions above 30, then functions without a score |
| `backend-crap.json`, `ui-crap.json`, `provider-mock-crap.json` | The same as JSON: `threshold`, `functions`, `above_threshold`, `unscored` |
| `dry-backend.txt`, `dry-ui.txt`, `dry-provider-mock.txt` | Advisory structural-duplication candidates from `dryer` (`--min-lines 10 --min-nodes 40 --threshold 0.85`) |
| `summary.txt` | Failed stages, if any |

### Diff-aware Dryer gate & regression rate tracker

`scripts/ci/check_dryer_diff.py` turns Dryer's full-tree report into a diff-aware PR gate: it fails (exit 1) only when a clone cluster at or above `--threshold` (default `0.85`) touches at least one changed file and is absent from an optional `--baseline-report`. Follow-up wiring into `.woodpecker/code-quality-crap.yaml` (left untouched here to avoid conflicting with concurrent workflow edits) is two lines per scope:

```bash
uv run --no-sync python scripts/ci/check_dryer_diff.py \
  --report test_reports/crap/dry-backend.txt --base origin/main --head HEAD
```


`scripts/crap_report.py` reads `.metrics/crap.edn` by default. It is a PEP 723 script
(`uv run scripts/crap_report.py`), so uv installs `edn-format` for it. `--check` makes it exit 1
when any function is above the threshold.

## Access

Open <https://gitea.thiocyanate.dev/polyweb/-/packages> through the private network.
Use a Gitea account with package read permission in the `polyweb` organization.
Each workflow uses a package such as `polyweb-api-mutation`, `polyweb-ui-quality`, or `polyweb-ui-bdd`.
Each version contains the pipeline number, rerun count, and a unique upload timestamp.
A matrix workflow also names its variant (`CI_ARTIFACT_VARIANT`) before the timestamp, as in
`pipeline-442-r0-rest-<timestamp>` for the `rest` shard of `ui-mutation`. `fetch_baseline.py`
finds a shard's newest report that way, the baseline of an incremental Stryker run.

`api-mutation` is incremental too. Its `fetch-baseline` step runs `fetch_mutmut_baseline.py`,
which restores `mutmut-baseline.json` into `mutants/` from the newest of the 25 newest
`polyweb-api-mutation` uploads whose run was on the same branch (`CI_COMMIT_BRANCH` in
`ci-metadata.json`), else from the newest run on `main`; a run on `main` takes `main`
baselines only. It restores only `.meta` files whose source still exists, and the report
keeps only files mutmut still mutates (`source_paths`, `do_not_mutate`), so excluded files
leave both the summary and the next baseline. Interrupted mutants (exit code 2) become
unchecked when the baseline is written. mutmut then regenerates every mutant from the
checkout and retests only the mutants of functions whose source hash changed or whose
covering test files changed; the report covers every mutant, with kept verdicts for the
rest. `summary.json` (`baseline`) and `summary.md` name the baseline the run started from,
or say it was a full run and why.

An incremental score is not a full-run score:

- mutmut maps tests to functions only for new or edited tests, so a new function that
  only existing tests reach (for example a helper extracted from a tested function) counts
  as "no tests";
- a mutant keeps its verdict when only a function it calls changed;
- mutmut does not retest for changes to `uv.lock`, `pyproject.toml`, `conftest.py`, or
  test helper modules that are not test files (such as
  `tests/unit/adapters/_brave_test_support.py` or `tests/encrypted_secrets_helpers.py`).

After such a change, and periodically on `main` (for example weekly, so branch runs start
from a fresh baseline), run the pipeline with `API_MUTATION_FULL=true`. Without a usable
baseline, or with that variable, mutmut tests every mutant; the step never fails.

The upload step also prints the package URL, download URL, size, and SHA256 checksum.

## Time limit

No CI job may outlive its worker VM. Each worker profile sets the VM's lifetime in
`scripts/gcp-ci-worker/workers.toml` (`lifetime_minutes`): 60 minutes by default and
120 minutes for the `mutation` profile that runs `api-mutation` and `ui-mutation`.
Three independent checks enforce it:

1. `run-and-log.sh` gives each test step at most the job limit minus 5 minutes
   (55 minutes, or 115 for mutation), which leaves time for the clone and the
   upload. It reads the lifetime from the VM's `ci-lifetime-minutes` metadata,
   which `worker.py` sets; anywhere else the limit is 60 minutes. On a GCP worker
   it also stops 2 minutes before the VM's own deadline, which matters on a
   reused VM. A stopped step exits with status 124 and prints a
   `CI_TIME_LIMIT_EXCEEDED` banner, also written to the uploaded log.
   `CI_STEP_TIMEOUT_SECONDS` can lower the limit for one step; it cannot raise it.
2. GCP deletes every worker VM at its lifetime through `--max-run-duration`, even
   if the guest hangs. Before deleting an idle VM, the autoscaler marks its agent
   `no_schedule` and checks the queue again, so Woodpecker cannot hand it a
   workflow while the VM is going away.
3. The autoscaler cancels any pipeline whose workflow has been marked running
   for the longest profile lifetime (120 minutes). Woodpecker applies timeouts on
   the agent, so a workflow whose VM disappeared would otherwise stay running on
   the server forever. The autoscaler journal logs `CI_TIME_LIMIT_EXCEEDED` with
   the pipeline and workflow. Its 5-minute liveness check usually cancels such a
   workflow much sooner.

The Woodpecker repository timeout is 120 minutes, so Woodpecker itself never stops
a mutation workflow first; the checks above bound every other workflow to its hour.

A stall is often intermittent. Rerun the pipeline once; if the same step stops
again, the last lines before the banner show what hung.

## Test metrics

Every step that uses `run-and-log.sh` records job-level resource use (layer 3)
from its container's cgroup: CPU time and average use of the VM's CPUs, CPU
throttling, peak memory, OOM kills, disk I/O, and pressure stall time. The
summary goes to the step output and `test_reports/ci-metrics/<step>.json`.

Test suites also write JUnit XML (layer 1) to `test_reports/junit/`:
pytest, Behave, Vitest and Playwright. With `POLYWEB_TEST_METRICS=1`:

- pytest adds per-test `metric.*` properties to its JUnit XML: wall time, CPU
  time, CPU-to-wall ratio, memory, and disk I/O (`tests/resource_metrics.py`).
- Vitest writes one JSON line per test to `test_reports/metrics/`: wall time,
  worker thread CPU time, and V8 heap (`polyweb-ui/src/test/resource-metrics.ts`).

Playwright and Behave rely on layer 3, because their work happens in browser,
server, or API processes outside the test runner. All of these files are in
the uploaded report ZIP. `CI_JOB_METRICS=0` turns off the step metrics.

## Credentials and network

The repository secret is `gitea_artifact_upload_token`.
It contains the token for the `ci-upload` account, with `write:package` scope.
Woodpecker exposes it only on manual events. Test steps do not receive this secret.
The secret has no image filter because the upload step executes commands rather than a plugin.
Set `GITEA_PACKAGE_OWNER` as a Woodpecker repository variable when the package
owner differs from `polyweb`. This keeps external package ownership separate
from the application brand and lets an existing package namespace move later.

The package write permission also permits deletion. Do not give this token to untrusted jobs.
Future production image uploads need separate credentials.

The uploader connects directly to tailnet address `100.64.0.2:443`.
It uses `gitea.thiocyanate.dev` for TLS SNI, certificate verification, and the HTTP Host header.
This preserves valid TLS when a Docker step does not use MagicDNS.
The uploader does not use a public fallback, an HTTP proxy, or an insecure TLS option.
It does not follow redirects with credentials.
The upload image uses a digest pin.

## Manual verification

1. Start a new manual pipeline after the configuration commit.
2. Select a test workflow. `ui-quality` gives a compact UI gate. `ui-bdd` runs the stubbed and visual browser suite. `code-quality-crap` writes the CRAP reports.
3. Confirm that its `upload-artifacts` step succeeds.
4. Open the package URL from that step.
5. Download the ZIP and inspect `ci-metadata.json` and the test log.

Start a new pipeline rather than restart an old pipeline tied to an earlier commit.
The configuration does not start a pipeline automatically.
`upload_gitea.py` prunes each workflow's oldest `pipeline-*` versions above `MAX_VERSIONS_PER_PACKAGE` (80) before uploading, and sweeps all workflow packages once on HTTP `403` so the owner stays well under Gitea's 2,000-version package quota. A physical storage cap on VPS disk use remains separate work.

## Local checks

These commands do not start CI jobs or contact Gitea:

```bash
uv run --no-sync --with pyyaml python -m unittest discover -s scripts/ci -p 'test_*.py' -v
uv run --no-sync ruff check scripts/ci scripts/crap_report.py
uv run --no-sync ty check
uv run --no-sync python scripts/ci/check_file_length.py
uv run --no-sync python scripts/ci/check_layer_boundaries.py
```

The UI jobs use Node 24 for static checks and unit tests, and the official
Playwright image for browser tests. The BDD job runs critical desktop
`@smoke` scenarios. It does not run `@live` or `@mobile` scenarios.

References: [Gitea Generic Package Registry](https://docs.gitea.com/usage/packages/generic/),
[Woodpecker workflow conditions](https://woodpecker-ci.org/docs/usage/workflow-syntax),
[Woodpecker secret filters](https://woodpecker-ci.org/docs/usage/secrets).
