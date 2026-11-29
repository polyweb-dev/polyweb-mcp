# Bombadil UI Property-Based Testing

This directory contains Polyweb's [Antithesis Bombadil](https://github.com/antithesishq/bombadil) (`@antithesishq/bombadil@0.8.0`) temporal property-based UI specification and DOM probe helpers.

## Files

- `polyweb.ts` — Top-level Bombadil specification exporting:
  - Built-in browser properties (`noHttpErrorCodes`, `noUncaughtExceptions`, `noUnhandledPromiseRejections`, `noConsoleErrors`)
  - Desktop layout and visual invariants (`noClippedOrOccludedControls`, `noDesktopHorizontalOverflow`, `noNestedMainLandmarks`, `noEmptyAccessibleButtons`, `noRawChromeArtifacts`, `noHiddenPaintedOverlays`, `noWaterfallOverlap`)
  - Temporal liveness (`loadingEventuallySettles` within 8 seconds)
  - Domain invariants (`routeNavigationConsistent`, `errorBannersAreUserFriendly`, `modalsCleanUpCleanly`)
  - Weighted action generator with authenticated dev-admin bootstrap (`admin1@example.com` from `scripts/seed_dev.py`) and desktop-only viewport resizing (`1024x768`, `1280x800`, `1440x900`, `1600x900`)
- `domProbes.ts` — False-positive-guarded DOM extraction helpers used by `polyweb.ts`
- `domGeometry.ts` — Shared visibility, modal-layer, and rectangle geometry helpers
- `tsconfig.json` — Strict TypeScript configuration checked via `pnpm typecheck:bombadil`

## Running Locally Against the Dev Stack

1. Start the provider mock dev stack (or run the mock, API, and UI directly):

```bash
scripts/linux/stack.sh dev up
```

Or run the three processes with `uv` and `pnpm` (using your worktree's `.env` ports):

```bash
# Terminal 1 — provider mock
uv run --project polyweb-provider-mock polyweb-provider-mock

# Seed disposable mock DB once (remove old polyweb.mock-dev.db first if recreating)
uv run python scripts/seed_dev.py --keys-from-mock http://127.0.0.1:8202

# Terminal 2 — backend API pointed at the mock DB and mock server
POLYWEB_DB=polyweb.mock-dev.db POLYWEB_PROVIDER_MOCK_URL=http://127.0.0.1:8202 uv run polyweb-api

# Terminal 3 — UI dev or preview server
cd polyweb-ui && pnpm dev
```

2. Run Bombadil against the running UI:

```bash
cd polyweb-ui
mkdir -p ../test_reports/ui-bombadil
pnpm exec bombadil browser test \
  --headless \
  --width 1280 \
  --height 800 \
  --time-limit 60s \
  --exit-on-violation \
  --output-path ../test_reports/ui-bombadil/trace.bin \
  --output-path-overwrite \
  http://127.0.0.1:5174 \
  bombadil/polyweb.ts
```

Set `CHROME=/path/to/chrome` if Chrome or Chromium is not on `PATH` (for example, when using Playwright's bundled Chromium).

## Typechecking the Specification

```bash
cd polyweb-ui
pnpm typecheck:bombadil
```

## Inspecting and Replaying a Failing Trace

Bombadil `0.8.0` writes a compressed binary trace file at `--output-path`.

- **Interactive web trace inspector:**
  ```bash
  cd polyweb-ui
  pnpm exec bombadil browser inspect ../test_reports/ui-bombadil/trace.bin
  ```
- **Terminal summary / JSONL export / screenshots:**
  ```bash
  cd polyweb-ui
  pnpm exec bombadil trace ../test_reports/ui-bombadil/trace.bin
  pnpm exec bombadil trace ../test_reports/ui-bombadil/trace.bin --json > ../test_reports/ui-bombadil/trace.jsonl
  pnpm exec bombadil trace ../test_reports/ui-bombadil/trace.bin --screenshots ../test_reports/ui-bombadil/screenshots
  ```
- **Replay a failing trace** (use the same viewport and flags as the failing run):
  ```bash
  cd polyweb-ui
  pnpm exec bombadil browser test \
    --width 1280 \
    --height 800 \
    --reproduce ../test_reports/ui-bombadil/trace.bin \
    http://127.0.0.1:5174 \
    bombadil/polyweb.ts
  ```
- **Shrink a failing trace** (experimental, best-effort):
  ```bash
  cd polyweb-ui
  pnpm exec bombadil browser shrink \
    --headless \
    --width 1280 \
    --height 800 \
    --trace ../test_reports/ui-bombadil/trace.bin \
    --output-path ../test_reports/ui-bombadil/trace-shrunk.bin \
    --output-path-overwrite \
    http://127.0.0.1:5174 \
    bombadil/polyweb.ts
  ```

## CI Workflow

Run the manual Woodpecker workflow `ui-bombadil` (`.woodpecker/ui-bombadil.yaml`). Pass `BOMB_DURATION_SECONDS` (default `60`) or `BOMB_EXIT_ON_VIOLATION` (default `1`) as pipeline variables when triggering. Artifacts (`ui-bombadil.log`, `trace.jsonl`, `summary.txt`, `summary.json`, bounded screenshots, and server logs) are published to Gitea as `polyweb-ui-bombadil`.
