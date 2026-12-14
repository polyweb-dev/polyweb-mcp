import { expect } from "@playwright/test"
import { Given, When, Then } from "./fixtures"
import { expectBalanceHover, expectSurfaceText, providerQuotaSurface } from "./providerQuotaUi"
import { seedVaultKey } from "./vaultStub"
import {
  braveCreditLimits,
  braveCreditLimitsAfterDebit,
  bravePlusTavilyLimits,
  setStubbedUsdTotals,
  setStubbedHistory,
  setStubbedProviderLimits,
  setStubbedProviderPatchReadbackRaw,
  setStubbedSecretPresence,
  stubbedGrantBodies,
  tavilyCreditLimits,
  tavilyCreditLimitsAfterAdvanced,
  tavilyCreditLimitsAfterBasic,
  tavilyFreeExhaustedLimits,
  tavilyGrantLimits,
  tavilyHistoryEvents,
  tavilyKeylessLimits,
  tavilyPaygoLimits,
  tavilyProdCreditLimits,
  tavilyUseTotals,
  ui7HistoryEvents,
  unknownCreditLimits,
  bravePlusParallelLimits,
} from "./backendStub"

/**
 * CARD-3 provider credit units (provider-credits.feature @ui7).
 *
 * All backend traffic is stubbed. Dashboard credit state is mutable
 * per scenario through the backendStub setters. Assertions use role and
 * label selectors, never layout selectors or sleeps. The card shows the
 * credit fraction ("4500 / 5000 Usd" split spans, never a "Usd left"
 * label), four leading actions, a source subtitle, and an info popover
 * with the call cost, call count, rate limit, last sync, usage page,
 * and vendor detail.
 */

/** Catalog display name of the stubbed provider id. */
function braveNoUse(): unknown[] {
  return []
}

function braveOneSearchUse(): unknown[] {
  return [
    {
      provider: "brave",
      operation: "search",
      spend_usd: "0.005",
      attempt_count: 1,
      volume_count: 1,
    },
  ]
}

function braveFractionalUse(): unknown[] {
  return [
    {
      provider: "brave",
      operation: "search",
      spend_usd: "0.011",
      attempt_count: 3,
      volume_count: 3,
    },
  ]
}

function fundsWithoutAllowance(): unknown[] {
  const limits = braveCreditLimits() as Array<Record<string, unknown>>
  const entry = { ...(limits[0] as Record<string, unknown>) }
  const auths = (entry.auths as Array<Record<string, unknown>>).map((auth) => ({
    ...auth,
    aggregate_pool: {
      ...((auth.aggregate_pool ?? {}) as Record<string, unknown>),
      allowance: null,
    },
  }))
  return [{ ...entry, auths }] as unknown[]
}

function manualAnchorLimits(): unknown[] {
  const limits = braveCreditLimits() as Array<Record<string, unknown>>
  const entry = { ...(limits[0] as Record<string, unknown>) }
  const auths = (entry.auths as Array<Record<string, unknown>>).map((auth) => ({
    ...auth,
    aggregate_pool: {
      ...((auth.aggregate_pool ?? {}) as Record<string, unknown>),
      manual_anchor: true,
    },
  }))
  return [{ ...entry, auths }] as unknown[]
}

function freeLimits(): unknown[] {
  const limits = braveCreditLimits() as Array<Record<string, unknown>>
  const entry = { ...(limits[0] as Record<string, unknown>) }
  const auths = (entry.auths as Array<Record<string, unknown>>).map((auth) => ({
    ...auth,
    aggregate_pool: null,
    usd_views: [
      {
        state: "unmetered",
        operation: "search",
        remaining_usd: null,
        local_remaining_usd: null,
        request_cost_usd: null,
        shared_pool_id: null,
        possible_standard_calls: null,
        price_version: null,
        priced: false,
      },
      {
        state: "unavailable",
        operation: "fetch",
        remaining_usd: null,
        local_remaining_usd: null,
        request_cost_usd: null,
        shared_pool_id: null,
        possible_standard_calls: null,
        price_version: null,
        priced: false,
      },
    ],
  }))
  return [{ ...entry, auths }] as unknown[]
}

function cloneLimits(limits: unknown[]): Array<Record<string, unknown>> {
  return JSON.parse(JSON.stringify(limits)) as Array<Record<string, unknown>>
}

function keyedAuth(entry: Record<string, unknown>): Record<string, unknown> {
  const auths = entry.auths as Array<Record<string, unknown>>
  return auths[0] as Record<string, unknown>
}

function setMinuteRate(limits: unknown[], remaining: string, limit: string): unknown[] {
  const entries = cloneLimits(limits)
  const auth = keyedAuth(entries[0] as Record<string, unknown>)
  const detail = auth.detail as Record<string, unknown>
  const windows = detail.rate_windows as Array<Record<string, unknown>>
  const minute = windows.find((entry) => entry.window === "1m")
  if (minute !== undefined) {
    minute.remaining = remaining
    minute.limit = limit
  } else {
    windows.push({
      bucket_id: "tavily:keyed:search:requests",
      limit,
      window: "1m",
      scope: "key",
      unit: "requests",
      remaining,
      reset_at: null,
      source: "vendor_headers",
      confidence: "observed",
    })
  }
  return entries
}

function tavilyDevConsumedLimits(): unknown[] {
  return setMinuteRate(tavilyCreditLimits(), "90", "100")
}

function tavilyProdConsumedLimits(): unknown[] {
  return setMinuteRate(tavilyProdCreditLimits(), "900", "1000")
}

function tavilyExhaustedWithRateLimits(): unknown[] {
  return setMinuteRate(tavilyFreeExhaustedLimits(), "0", "100")
}

function tavilyLongZeroDecimalLimits(): unknown[] {
  const entries = cloneLimits(tavilyCreditLimits())
  const auth = keyedAuth(entries[0] as Record<string, unknown>)
  const views = auth.usd_views as Array<Record<string, unknown>>
  views[0] = { ...views[0], request_cost_usd: "0.008000000" }
  views[1] = { ...views[1], request_cost_usd: "0.001600000" }
  const search = auth.search as Record<string, unknown>
  const fetch = auth.fetch as Record<string, unknown>
  auth.search = {
    ...search,
    budget: { ...((search.budget ?? {}) as Record<string, unknown>), standard_native_cost: "1.000000000" },
  }
  auth.fetch = {
    ...fetch,
    budget: { ...((fetch.budget ?? {}) as Record<string, unknown>), standard_native_cost: "0.200000000" },
  }
  return entries
}

function tavilyStaleLimits(): unknown[] {
  const entries = cloneLimits(tavilyCreditLimits())
  const auth = keyedAuth(entries[0] as Record<string, unknown>)
  auth.aggregate_pool = { ...(auth.aggregate_pool as Record<string, unknown>), stale: true }
  const detail = auth.detail as Record<string, unknown>
  auth.detail = { ...detail, stale: true }
  return entries
}

function tavilyUnknownLimits(): unknown[] {
  const entries = cloneLimits(tavilyCreditLimits())
  const auth = keyedAuth(entries[0] as Record<string, unknown>)
  auth.aggregate_pool = null
  auth.free_tiers = []
  auth.paid_tiers = []
  auth.usd_views = [
    {
      state: "unknown",
      operation: "search",
      remaining_usd: null,
      local_remaining_usd: null,
      request_cost_usd: null,
      shared_pool_id: null,
      possible_standard_calls: null,
      price_version: null,
      priced: false,
    },
    {
      state: "unknown",
      operation: "fetch",
      remaining_usd: null,
      local_remaining_usd: null,
      request_cost_usd: null,
      shared_pool_id: null,
      possible_standard_calls: null,
      price_version: null,
      priced: false,
    },
  ]
  const detail = auth.detail as Record<string, unknown>
  auth.detail = {
    ...detail,
    native_balance: null,
    native_allowance: null,
    reset_at: null,
    reset_rule: "unknown",
    last_sync_at: null,
    rate_windows: [],
    retry_after_seconds: null,
  }
  return entries
}

Given("the stubbed provider limits show {string}", async ({}, kind: string) => {
  if (kind === "Brave finite credits") setStubbedProviderLimits(braveCreditLimits())
  else if (kind === "Brave finite credits after debit") setStubbedProviderLimits(braveCreditLimitsAfterDebit())
  else if (kind === "Brave unknown credits") setStubbedProviderLimits(unknownCreditLimits())
  else if (kind === "Brave funds without allowance") setStubbedProviderLimits(fundsWithoutAllowance())
  else if (kind === "Brave free credits") setStubbedProviderLimits(freeLimits())
  else if (kind === "Brave manual balance") setStubbedProviderLimits(manualAnchorLimits())
  else if (kind === "Tavily finite credits") setStubbedProviderLimits(tavilyCreditLimits())
  else if (kind === "Tavily finite credits after basic") setStubbedProviderLimits(tavilyCreditLimitsAfterBasic())
  else if (kind === "Tavily finite credits after advanced") setStubbedProviderLimits(tavilyCreditLimitsAfterAdvanced())
  else if (kind === "Tavily keyless credits") setStubbedProviderLimits(tavilyKeylessLimits())
  else if (kind === "Tavily free exhausted") setStubbedProviderLimits(tavilyFreeExhaustedLimits())
  else if (kind === "Tavily exhausted with consumed rate") setStubbedProviderLimits(tavilyExhaustedWithRateLimits())
  else if (kind === "Tavily dev consumed rate") setStubbedProviderLimits(tavilyDevConsumedLimits())
  else if (kind === "Tavily prod consumed rate") setStubbedProviderLimits(tavilyProdConsumedLimits())
  else if (kind === "Tavily long zero decimals") setStubbedProviderLimits(tavilyLongZeroDecimalLimits())
  else if (kind === "Tavily stale credits") setStubbedProviderLimits(tavilyStaleLimits())
  else if (kind === "Tavily unknown credits") setStubbedProviderLimits(tavilyUnknownLimits())
  else if (kind === "Tavily paygo overage") setStubbedProviderLimits(tavilyPaygoLimits())
  else if (kind === "Tavily grant credits") setStubbedProviderLimits(tavilyGrantLimits())
  else if (kind === "Tavily prod credits") setStubbedProviderLimits(tavilyProdCreditLimits())
  else if (kind === "Brave and Tavily finite credits") setStubbedProviderLimits(bravePlusTavilyLimits())
  else if (kind === "Brave finite credits plus Parallel card") setStubbedProviderLimits(bravePlusParallelLimits())
  else throw new Error(`Unknown provider limits kind: ${kind}`)
})

Given("the stubbed credit totals show {string}", async ({}, kind: string) => {
  if (kind === "Brave no use") setStubbedUsdTotals(braveNoUse())
  else if (kind === "Brave one search use") setStubbedUsdTotals(braveOneSearchUse())
  else if (kind === "Brave fractional use") setStubbedUsdTotals(braveFractionalUse())
  else if (kind === "Tavily no use") setStubbedUsdTotals([])
  else if (kind === "Tavily search and extract use") setStubbedUsdTotals(tavilyUseTotals())
  else throw new Error(`Unknown credit totals kind: ${kind}`)
})

Given("the stubbed credit history shows {string}", async ({}, kind: string) => {
  if (kind === "Brave credit history") {
    setStubbedHistory("brave", { events: ui7HistoryEvents(), nextCursor: null, error: null })
    return
  }
  if (kind === "Tavily credit history") {
    setStubbedHistory("tavily", { events: tavilyHistoryEvents(), nextCursor: null, error: null })
    return
  }
  throw new Error(`Unknown credit history kind: ${kind}`)
})

/** Open one dialog of a provider card through its `…` menu. */
async function openCardMenuItem(
  page: import("@playwright/test").Page,
  provider: string,
  label: string,
): Promise<void> {
  await providerQuotaSurface(page, provider)
    .getByRole("button", { name: new RegExp("Actions for " + provider, "i") })
    .click()
  await page.getByRole("button", { name: label, exact: true }).click()
}

/** A card action is either a visible button or an item of the card `…` menu. */
async function expectCardAction(
  page: import("@playwright/test").Page,
  card: import("@playwright/test").Locator,
  label: string,
): Promise<void> {
  const direct = card.getByRole("button", { name: new RegExp(label, "i") })
  if ((await direct.count()) > 0) {
    await expect(direct.first()).toBeVisible()
    return
  }
  await card.getByRole("button", { name: /^Actions for /i }).click()
  await expect(page.getByRole("button", { name: label, exact: true })).toBeVisible()
  await page.keyboard.press("Escape")
}

When("I open the credit manual entry for {string}", async ({ page }, provider: string) => {
  await openCardMenuItem(page, provider, "Set balance")
  await expect(page.getByText("Allowance (USD)")).toBeVisible()
})

When("I open the credit grant for {string}", async ({ page }, provider: string) => {
  await openCardMenuItem(page, provider, "Set budget")
  await expect(page.getByText("Search budget (USD)")).toBeVisible()
})

When("I open the credit history for {string}", async ({ page }, provider: string) => {
  await openCardMenuItem(page, provider, "View balance history")
  await expect(page.getByRole("heading", { name: /balance history$/i })).toBeVisible()
})

When("I open the credit details for {string}", async ({ page }, provider: string) => {
  await providerQuotaSurface(page, provider)
    .getByRole("button", { name: new RegExp("Credit details for " + provider, "i") })
    .click()
  await expect(page.getByText("Quota details")).toBeVisible()
})

When("I cancel the credit dialog", async ({ page }) => {
  await page.keyboard.press("Escape")
})

/** "$4.50 / $5.00" or "1,000 / 1,000 credits" as split spans of one figure in the provider's rows. */
async function expectFigure(surface: import("@playwright/test").Locator, value: string): Promise<void> {
  const fraction = value.match(/^(\$?\d[\d.,]*)\s*\/\s*(\$?\d[\d.,]*)(?:\s+(\S.*))?$/)
  if (fraction === null) {
    await expectSurfaceText(surface, value)
    return
  }
  const [, remaining, total, unit] = fraction as unknown as [string, string, string, string | undefined]
  await expect(surface.getByText(`/ ${total}`, { exact: true }).first()).toBeVisible()
  await expectSurfaceText(surface, `${remaining} / ${total}${unit === undefined ? "" : " " + unit}`)
}

Then("the {word} balance should show {string}", async ({ page }, provider: string, value: string) => {
  await expectFigure(providerQuotaSurface(page, provider), value)
})

Then("the {word} balance hover text should contain {string}", async ({ page }, provider: string, text: string) => {
  await expectBalanceHover(providerQuotaSurface(page, provider), text)
})

Then("the {word} row should show no bar or percent", async ({ page }, provider: string) => {
  const surface = providerQuotaSurface(page, provider)
  await expect(surface.first()).toBeVisible()
  await expect(page.getByRole("progressbar")).toHaveCount(0)
  await expect(surface.locator('td[data-label="Balance"]').getByText(/%/)).toHaveCount(0)
  await expect(page.getByText("Allowance left", { exact: true })).toHaveCount(0)
})

Then("the Brave row should show {string} with no total", async ({ page }, remaining: string) => {
  const surface = providerQuotaSurface(page, "Brave")
  await expectSurfaceText(surface, remaining)
  await expect(surface.getByRole("progressbar")).toHaveCount(0)
  await expect(surface.getByText(/^\/ \d/)).toHaveCount(0)
})

Then("the Brave row should not show {string}", async ({ page }, text: string) => {
  await expectSurfaceText(providerQuotaSurface(page, "Brave"), text, false)
})

Then("the Brave row should show the {string} action", async ({ page }, label: string) => {
  await expectCardAction(page, providerQuotaSurface(page, "Brave"), label)
})

Then("the Brave row should offer no Refresh action", async ({ page }) => {
  const surface = providerQuotaSurface(page, "Brave")
  await expect(surface.first()).toBeVisible()
  await expect(surface.getByRole("button", { name: /Refresh/i })).toHaveCount(0)
})

Then("the Brave rate window {string} should show {string} with {string} on hover", async ({ page }, label: string, percent: string, count: string) => {
  const window = providerQuotaSurface(page, "Brave").getByRole("group").filter({ hasText: label })
  await expect(window).toContainText(percent)
  await expect(window).toHaveAttribute("title", new RegExp("^" + count.replace(/[.*+?^${}()|[\]\\/]/g, "\\$&")))
})

Then("the credit details should show {string}", async ({ page }, text: string) => {
  const popover = page.locator('[data-slot="popover-content"]')
  await expect(popover).toBeVisible()
  const ratePrefix = "Search and fetch rate limit "
  if (text.startsWith(ratePrefix)) {
    const value = text.slice(ratePrefix.length).trim()
    await expect(popover.getByText("Search and fetch rate limit", { exact: true })).toBeVisible()
    await expect(popover.getByText(value, { exact: true })).toBeVisible()
    return
  }
  await expect(popover).toContainText(text)
})

Then("the price note should show {string}", async ({ page }, text: string) => {
  await expect(page.locator("main")).toContainText(text)
})

Then("the price note should have no {string} row for {string}", async ({ page }, operation: string, provider: string) => {
  const note = page.locator("section", { hasText: "How credit units are priced" })
  await expect(note).toBeVisible()
  const row = note.getByRole("row", { name: new RegExp(provider + ".*" + operation, "i") })
  await expect(row).toHaveCount(0)
})

Then("the manual entry should show {string}", async ({ page }, text: string) => {
  await expect(page.getByText(text, { exact: false }).first()).toBeVisible()
})

Then("the grant form should show {string}", async ({ page }, text: string) => {
  await expect(page.getByText(text, { exact: false }).first()).toBeVisible()
})

Then("the grant form should have no fetch field", async ({ page }) => {
  await expect(page.getByLabel(/Fetch budget/i)).toHaveCount(0)
})

Then("the history modal should show {string}", async ({ page }, text: string) => {
  await expect(page.getByRole("dialog")).toContainText(text)
})

/**
 * Tavily native Credits (provider-credits.feature U7-T*, quota-display Q-T*).
 *
 * Mirrors the Brave structure with Tavily fields: the balance reads in
 * credits with no bar, and USD stays inside the hover text and the info
 * disclosure.
 */

function tavilyCard(page: import("@playwright/test").Page) {
  return providerQuotaSurface(page, "Tavily")
}

Then("the Tavily row should show the {string} action", async ({ page }, label: string) => {
  await expectCardAction(page, tavilyCard(page), label)
})

Then("the Tavily row should offer no Set balance action", async ({ page }) => {
  const card = tavilyCard(page)
  await card.getByRole("button", { name: /^Actions for /i }).click()
  await expect(page.getByRole("button", { name: "Set balance", exact: true })).toHaveCount(0)
  await page.keyboard.press("Escape")
})

Then("the Tavily row should show no minute bar", async ({ page }) => {
  const card = tavilyCard(page)
  await expect(card.getByRole("progressbar")).toHaveCount(0)
  await expectSurfaceText(card, "Minute headroom", false)
  await expectSurfaceText(card, "requests/minute", false)
})

Then("the Tavily row outside the popover should not show {string}", async ({ page }, text: string) => {
  await expectSurfaceText(tavilyCard(page), text, false)
})

Then("the credit details should show rows in order {string}", async ({ page }, order: string) => {
  const labels = order.split(",").map((entry) => entry.trim()).filter((entry) => entry !== "")
  const popover = page.locator('[data-slot="popover-content"]')
  await expect(popover).toBeVisible()
  const text = ((await popover.textContent()) ?? "").replace(/\s+/g, " ")
  let cursor = -1
  for (const label of labels) {
    const index = text.indexOf(label, cursor + 1)
    expect(index).toBeGreaterThan(cursor)
    cursor = index
  }
})

Then("the credit details should eventually show {string}", async ({ page }, text: string) => {
  const popover = page.locator('[data-slot="popover-content"]')
  const ratePrefix = "Search and fetch rate limit "
  if (text.startsWith(ratePrefix)) {
    const value = text.slice(ratePrefix.length).trim()
    await expect(popover.getByText("Search and fetch rate limit", { exact: true })).toBeVisible({ timeout: 10_000 })
    await expect(popover.getByText(value, { exact: true })).toBeVisible({ timeout: 10_000 })
    return
  }
  await expect(popover).toContainText(text, { timeout: 10_000 })
})

Then("the credit details should not show {string}", async ({ page }, text: string) => {
  await expect(page.locator('[data-slot="popover-content"]')).not.toContainText(text)
})

When("I open the Tavily credit grant", async ({ page }) => {
  await openCardMenuItem(page, "Tavily", "Set budget")
  await expect(page.getByText("Search budget (USD)")).toBeVisible()
})

Then("the {string} grant field should show {string}", async ({ page }, label: string, value: string) => {
  await expect(page.getByLabel(label)).toHaveValue(value)
})

When("I type {string} into the {string} grant field", async ({ page }, value: string, label: string) => {
  await page.getByLabel(label).fill(value)
})

When("I save the credit grant", async ({ page }) => {
  await page.getByRole("button", { name: /^Save budget$/i }).click()
})

Then("the submitted grant should carry {string} {string}", async ({}, field: string, value: string) => {
  await expect.poll(() => {
    const bodies = stubbedGrantBodies()
    const last = bodies[bodies.length - 1] as Record<string, unknown> | undefined
    return last === undefined ? "" : String(last[field] ?? "")
  }).toBe(value)
})

Then("the playground search error should show {string}", async ({ page }, text: string) => {
  await expect(page.locator("main")).toContainText(text, { timeout: 10_000 })
})

Then("the search telemetry should show {string}", async ({ page }, text: string) => {
  await expect(page.getByText(text, { exact: true }).first()).toBeVisible({ timeout: 10_000 })
})

function tavilyCardTierSelect(page: import("@playwright/test").Page) {
  return tavilyCard(page).getByRole("combobox", { name: "Tavily rate tier (key environment)", exact: true })
}

/** The compact option label of one key environment in the shared select. */
function tierLabel(env: string): string {
  return env === "prod" ? "Production" : "Development"
}

async function chooseCardTier(page: import("@playwright/test").Page, env: string): Promise<void> {
  const select = tavilyCardTierSelect(page)
  await expect(select).toBeVisible()
  await expect(select).toBeEnabled()
  await select.click()
  await page.getByRole("option", { name: tierLabel(env), exact: true }).click()
}

When("I choose the Tavily row rate tier {string}", async ({ page }, env: string) => {
  await chooseCardTier(page, env)
})

When("I choose the Tavily row rate tier {string} without waiting", async ({ page }, env: string) => {
  await chooseCardTier(page, env)
})

When("I replace the Tavily credential while the PATCH is pending", async ({ page }) => {
  void page
  setStubbedSecretPresence("tavily", "missing")
})

Then("the Tavily row rate tier should be disabled while pending", async ({ page }) => {
  await expect(tavilyCardTierSelect(page)).toBeDisabled()
})

Then("the Tavily row rate tier should show {string}", async ({ page }, env: string) => {
  const select = tavilyCardTierSelect(page)
  await expect(select).toBeVisible()
  await expect(select).toContainText(tierLabel(env))
  await expectSurfaceText(tavilyCard(page), "requests/min", false)
})

Then("the Tavily row read-only rate text should show {string}", async ({ page }, text: string) => {
  const card = tavilyCard(page)
  await expect(card.getByText(text, { exact: true })).toBeVisible()
  await expect(tavilyCardTierSelect(page)).toHaveCount(0)
})

Given("a Tavily vault key {string} exists", async ({}, label: string) => {
  seedVaultKey("tavily", label)
})

Then("Tavily should have no rate tier control or bar", async ({ page }) => {
  await expect(
    page.getByRole("combobox", { name: "Tavily rate tier (key environment)", exact: true })
  ).toHaveCount(0)
  await expect(page.getByRole("progressbar")).toHaveCount(0)
})

Then("the Tavily row keyless rate text should show {string}", async ({ page }, text: string) => {
  const card = tavilyCard(page)
  await expect(card.getByText(text, { exact: true })).toBeVisible()
  await expect(tavilyCardTierSelect(page)).toHaveCount(0)
})

When("I focus the Tavily credit details control with the keyboard", async ({ page }) => {
  const control = tavilyCard(page).getByRole("button", { name: /Credit details for Tavily/i })
  await expect(control).toBeVisible()
  for (let stop = 0; stop < 30; stop += 1) {
    const focused = await control.evaluate((node) => node === document.activeElement)
    if (focused) return
    await page.keyboard.press("Tab")
  }
  await control.focus()
  await expect(control).toBeFocused()
})

When("I activate the focused Tavily credit details control", async ({ page }) => {
  await page.keyboard.press("Enter")
  await expect(page.getByText("Quota details")).toBeVisible()
})

Then("the Tavily details control regains focus", async ({ page }) => {
  await expect(tavilyCard(page).getByRole("button", { name: /Credit details for Tavily/i })).toBeFocused()
})

Then("the Tavily details popover should stay within the viewport", async ({ page }) => {
  const popover = page.locator('[data-slot="popover-content"]')
  await expect(popover).toBeVisible()
  const geometry = await popover.evaluate((node) => {
    const rect = node.getBoundingClientRect()
    return {
      left: rect.left,
      right: rect.right,
      top: rect.top,
      bottom: rect.bottom,
      viewportWidth: window.innerWidth,
      viewportHeight: window.innerHeight,
    }
  })
  expect(geometry.left).toBeGreaterThanOrEqual(0)
  expect(geometry.top).toBeGreaterThanOrEqual(0)
  expect(geometry.right).toBeLessThanOrEqual(geometry.viewportWidth)
  expect(geometry.bottom).toBeLessThanOrEqual(geometry.viewportHeight)
})

Given("the Tavily provider PATCH readback will be missing", async () => {
  setStubbedProviderPatchReadbackRaw(undefined)
})
