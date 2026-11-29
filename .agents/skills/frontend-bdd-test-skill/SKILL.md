---
name: frontend-bdd-test-skill
description: Use when you add or debug Playwright-BDD scenarios in polyweb-ui/tests, regenerate specs with bddgen, or choose scenario tags. Polyweb's bddgen workflow, stub hook, tag contract and snapshot layout.
---

# Polyweb Playwright-BDD Quirks

`AGENTS.md` says when to write a BDD scenario; `.agents/skills/woodpecker-ci` covers running `ui-bdd` on CI (`PLAYWRIGHT_GREP`). This skill lists what is specific to `polyweb-ui/tests/`.

## Layout and generation

- Gherkin is in `tests/features/`, steps are in `tests/steps/*.steps.ts`, and API stubs are in `tests/steps/*Stub.ts`.
- `bddgen` writes the specs to `tests/features-gen/`. Never edit them. `pnpm test:e2e` runs `bddgen` first, but a direct `pnpm exec playwright test` does not, so run `pnpm bddgen` before it:

  ```bash
  pnpm bddgen && pnpm exec playwright test --project chromium --grep "@quota"
  ```

- A "missing step definition" error usually means stale specs. If you deleted or renamed a feature, delete `tests/features-gen/` and run `pnpm bddgen` again.
- Import `Given`, `When`, `Then`, `Before` and `After` from `./fixtures`, never from `playwright-bdd`, so that every step uses the same `test` instance.
- `pnpm typecheck:e2e` type-checks `tests/`.

## Stub hook and tags

- The `Before` hook in `tests/steps/fixtures.ts` runs only for scenarios tagged `@stub` or `@visual`. It resets the stub state and calls `installBackendStub(page)`, which serves the API from in-memory fixtures and signs in as a system administrator. A scenario without either tag talks to the real API on `127.0.0.1:8001`.
- Writes in a stubbed scenario stay in memory. Account steps narrow the permissions or replace the session after the hook.
- Tags: `@stub` for stubbed scenarios, `@visual` for screenshot and keyboard scenarios, `@smoke` for the default CI gate, `@live` for real providers (not run on CI), `@mobile` (not run on CI; only desktop is supported).
- Projects & workers: `chromium` runs everything except `@serial` in parallel (`PLAYWRIGHT_WORKERS` in CI = `min(12, cores)` in `scripts/ci/run-ui-bdd.sh`; local defaults to 1 worker because the dev host is slow). Tag a scenario `@serial` when it relies on fixed delays, held responses, or late responses — `chromium-serial` runs `@serial` on 1 worker in a second pass after the parallel pass. Pass `--project` locally so you get the set you expect. A scenario must never depend on state left by another scenario.

## Ports and snapshots

- The web server port is `PLAYWRIGHT_PORT`, then `VITE_PORT`, then `5174`. `PLAYWRIGHT_BASE_URL` overrides the URL. Playwright reuses a dev server that is already running on that port.
- Screenshot baselines are in `tests/snapshots/<project>/<spec path>/`. Update a baseline only when the visual change is intended, and say so in the PR.
- Use Bombadil specs (`bombadil/`, workflow `ui-bombadil`) for invariants that must hold in every UI state, not Gherkin.
