import { expect } from "@playwright/test"
import { test as base, createBdd } from "playwright-bdd"
import {
  installBackendStub,
  resetExecutionTraffic,
  resetStubbedSystemPermissions,
  resetSystemCacheConfigGetCount,
  resetUnstubbedApiRequests,
  unstubbedApiRequests,
} from "./backendStub"
import { resetVaultStub } from "./vaultStub"

/**
 * Keep the BDD fixture surface in one place so every generated scenario uses
 * the same Playwright test instance and the shared browser context.
 */
export const test = base.extend({})

export const { Given, When, Then, Before, After } = createBdd(test)

/**
 * State-neutrality guard: stubbed scenarios serve the backend from fixed
 * in-memory fixtures (see backendStub.ts) instead of the live backend at
 * 127.0.0.1:8001. Writes inside the scenario (routing PUT, secret PUT/DELETE,
 * provider PATCH) stay in memory — the real backend is never mutated, and
 * screenshots/counts render from deterministic state.
 *
 * Session: the stub signs the browser in as a role-less system administrator
 * (all system permissions from GET /api/v1/system/access). Account steps
 * narrow the system permissions or replace the session after this hook.
 *
 * Tagging contract: `@visual` marks screenshot/keyboard scenarios, `@stub`
 * marks stubbed non-visual scenarios. Live-integration coverage stays real:
 * the playground live-search and activity-privacy scenarios carry neither tag.
 */
Before({ tags: "@visual or @stub" }, async ({ page }) => {
  resetStubbedSystemPermissions()
  resetSystemCacheConfigGetCount()
  resetVaultStub()
  resetUnstubbedApiRequests()
  // Per scenario, not per tab: a second tab's installBackendStub must keep
  // the search and fetch log of the first tab.
  resetExecutionTraffic()
  await installBackendStub(page)
})

After({ tags: "@visual or @stub" }, async () => {
  expect(
    unstubbedApiRequests(),
    "Unstubbed API requests escaped into the catch-all route"
  ).toEqual([])
})
