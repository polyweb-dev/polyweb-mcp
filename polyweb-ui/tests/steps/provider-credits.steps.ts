import { expect } from "@playwright/test"
import { Given, When, Then } from "./fixtures"
import { providerQuotaCard, providerQuotaSurface } from "./providerQuotaUi"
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
function barName(provider: string): string {
  return (provider === "Brave" ? "Brave Search" : provider) + " balance remaining"
}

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

Then("the Brave credit bar should show {string} percent", async ({ page }, value: string) => {
  const bar = page.getByRole("progressbar", { name: barName("Brave") })
  await expect(bar).toBeVisible()
  await expect(bar).toHaveAttribute("aria-valuenow", value)
  await expect(page.locator("main")).toContainText(value === "90" ? "90%" : value + "%")
})

Then("the Brave card should show {string}", async ({ page }, value: string) => {
  const card = providerQuotaSurface(page, "Brave")
  const fraction = value.match(/(\$?\d[\d.,]*)\s*\/\s*(\$?\d[\d.,]*)\s*USD/i)
  if (fraction !== null) {
    const remaining = fraction[1] as string
    const total = fraction[2] as string
    await expect(card.getByText(remaining, { exact: true })).toBeVisible()
    await expect(card.getByText(`/ ${total}`, { exact: true })).toBeVisible()
    await expect(card.getByText("USD", { exact: true }).first()).toBeVisible()
    const normalized = ((await card.textContent()) ?? "").replace(/\s+/g, "")
    expect(normalized).toContain(remaining + "/" + total + "USD")
    return
  }
  await expect(card).toContainText(value)
})

Then("the Brave card should show {string} with no total", async ({ page }, remaining: string) => {
  const surface = providerQuotaSurface(page, "Brave")
  await expect(surface).toBeVisible()
  await expect(surface).toContainText(remaining)
  await expect(surface.getByRole("progressbar", { name: barName("Brave") })).toHaveCount(0)
  await expect(surface.getByText(/^\/ \d/)).toHaveCount(0)
})

Then("the Brave card should not show {string}", async ({ page }, text: string) => {
  await expect(providerQuotaSurface(page, "Brave")).not.toContainText(text)
})

Then("the Brave card should show the {string} action", async ({ page }, label: string) => {
  await expectCardAction(page, providerQuotaSurface(page, "Brave"), label)
})

Then("the Brave card should offer no Refresh action", async ({ page }) => {
  const card = providerQuotaSurface(page, "Brave")
  await expect(card).toBeVisible()
  await expect(card.getByRole("button", { name: /Refresh/i })).toHaveCount(0)
})

Then("the Brave card subtitle should contain {string}", async ({ page }, text: string) => {
  const card = providerQuotaSurface(page, "Brave")
  await expect(card).toContainText(text)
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

Then("the Brave USD value should carry {string} hover text", async ({ page }, text: string) => {
  const card = providerQuotaSurface(page, "Brave")
  const value = card.locator('span[title="' + text + '"]')
  await expect(value.first()).toBeVisible()
  await expect(value.first()).toHaveAttribute("title", text)
  await expect(value.first()).toHaveAttribute("aria-label", text)
})

Then("the Brave card should show one credit bar", async ({ page }) => {
  const card = providerQuotaSurface(page, "Brave")
  await expect(card.getByRole("progressbar", { name: barName("Brave") })).toHaveCount(1)
})

Then("the Brave card should show no credit bar", async ({ page }) => {
  const card = providerQuotaSurface(page, "Brave")
  await expect(card).toBeVisible()
  await expect(card.getByRole("progressbar", { name: barName("Brave") })).toHaveCount(0)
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
 * Mirrors the Brave structure with Tavily fields: the native bar carries the
 * aria label "Tavily native Credits remaining", the fraction reads in Credits,
 * and USD stays inside the info disclosure. Brave steps above are untouched.
 */

/** Catalog display name of the Tavily native bar. */
function tavilyBarName(): string {
  return "Tavily native Credits remaining"
}

function tavilyCard(page: import("@playwright/test").Page) {
  return providerQuotaSurface(page, "Tavily")
}

Then("the Tavily credit bar should show {string} percent", async ({ page }, value: string) => {
  const bar = page.getByRole("progressbar", { name: tavilyBarName() })
  await expect(bar).toBeVisible()
  await expect(bar).toHaveAttribute("aria-valuenow", value)
  await expect(page.locator("main")).toContainText(value + "%")
})

Then("the Tavily card should show {string}", async ({ page }, value: string) => {
  const card = tavilyCard(page)
  const fraction = value.match(/(\d[\d.,]*)\s*\/\s*(\d[\d.,]*)\s*Tavily credits/)
  if (fraction !== null) {
    const remaining = fraction[1] as string
    const total = fraction[2] as string
    await expect(card.getByText(remaining, { exact: true })).toBeVisible()
    await expect(card.getByText(`/ ${total}`, { exact: true })).toBeVisible()
    await expect(card.getByText("Tavily credits", { exact: true }).first()).toBeVisible()
    const normalized = ((await card.textContent()) ?? "").replace(/\s+/g, "")
    expect(normalized).toContain(remaining + "/" + total + "Tavilycredits")
    return
  }
  await expect(card).toContainText(value)
})

Then("the Tavily card should show {string} with no total", async ({ page }, remaining: string) => {
  const card = tavilyCard(page)
  await expect(card.getByText(remaining, { exact: true })).toBeVisible()
  await expect(card.getByText("Tavily credits", { exact: true }).first()).toBeVisible()
  await expect(card.getByText(/^\/ \d/)).toHaveCount(0)
})

Then("the Tavily card should show the {string} action", async ({ page }, label: string) => {
  await expectCardAction(page, tavilyCard(page), label)
})

Then("the Tavily card should offer no Set balance action", async ({ page }) => {
  const card = tavilyCard(page)
  await card.getByRole("button", { name: /^Actions for /i }).click()
  await expect(page.getByRole("button", { name: "Set balance", exact: true })).toHaveCount(0)
  await page.keyboard.press("Escape")
})

Then("the Tavily card subtitle should contain {string}", async ({ page }, text: string) => {
  await expect(tavilyCard(page)).toContainText(text)
})

Then("the Tavily card should show one credit bar", async ({ page }) => {
  const card = tavilyCard(page)
  await expect(card.getByRole("progressbar", { name: tavilyBarName() })).toHaveCount(1)
  await expect(card.getByRole("progressbar")).toHaveCount(1)
})

Then("the Tavily card should show no credit bar", async ({ page }) => {
  const card = tavilyCard(page)
  await expect(card).toBeVisible()
  await expect(card.getByRole("progressbar", { name: tavilyBarName() })).toHaveCount(0)
  await expect(card.getByRole("progressbar")).toHaveCount(0)
})

Then("the Tavily card should show the {string} bar title", async ({ page }, title: string) => {
  const card = tavilyCard(page)
  await expect(card.getByText(title, { exact: true }).first()).toBeVisible()
})

Then("the Tavily credit percent should be vertically centered on its track", async ({ page }) => {
  const card = tavilyCard(page)
  const bar = card.getByRole("progressbar", { name: tavilyBarName() })
  await expect(bar).toBeVisible()
  const percent = card.getByText(/^\d+(\.\d)?%$/).first()
  await expect(percent).toBeVisible()
  const barBox = await bar.boundingBox()
  const percentBox = await percent.boundingBox()
  if (barBox === null || percentBox === null) throw new Error("Missing bar geometry")
  const barCenter = barBox.y + barBox.height / 2
  const percentCenter = percentBox.y + percentBox.height / 2
  expect(Math.abs(barCenter - percentCenter)).toBeLessThanOrEqual(2)
})

Then("the Tavily card should show no minute bar", async ({ page }) => {
  const card = tavilyCard(page)
  await expect(card.getByRole("progressbar", { name: /search and extract limits remaining/i })).toHaveCount(0)
  await expect(card).not.toContainText("Minute headroom")
  await expect(card).not.toContainText("requests/minute")
})

Then("the Tavily card outside the popover should not show {string}", async ({ page }, text: string) => {
  await expect(tavilyCard(page)).not.toContainText(text)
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

When("I choose the Tavily card rate tier {string}", async ({ page }, env: string) => {
  await chooseCardTier(page, env)
})

When("I choose the Tavily card rate tier {string} without waiting", async ({ page }, env: string) => {
  await chooseCardTier(page, env)
})

When("I replace the Tavily credential while the PATCH is pending", async ({ page }) => {
  void page
  setStubbedSecretPresence("tavily", "missing")
})

Then("the Tavily card rate tier should be disabled while pending", async ({ page }) => {
  await expect(tavilyCardTierSelect(page)).toBeDisabled()
})

Then("the Tavily card rate tier should show {string}", async ({ page }, env: string) => {
  const select = tavilyCardTierSelect(page)
  await expect(select).toBeVisible()
  await expect(select).toContainText(tierLabel(env))
  await expect(tavilyCard(page)).not.toContainText("1000 requests/min")
  await expect(tavilyCard(page)).not.toContainText("100 requests/min")
})

Then("the Tavily card read-only rate text should show {string}", async ({ page }, text: string) => {
  const card = tavilyCard(page)
  await expect(card.getByText(text, { exact: true })).toBeVisible()
  await expect(tavilyCardTierSelect(page)).toHaveCount(0)
})

Given("a Tavily vault key {string} exists", async ({}, label: string) => {
  seedVaultKey("tavily", label)
})

Then("Tavily should have no allowance card or rate tier control", async ({ page }) => {
  await expect(providerQuotaCard(page, "Tavily")).toHaveCount(0)
  await expect(
    page.getByRole("combobox", { name: "Tavily rate tier (key environment)", exact: true })
  ).toHaveCount(0)
  await expect(page.getByRole("progressbar", { name: tavilyBarName() })).toHaveCount(0)
})

Then("the Tavily card keyless rate text should show {string}", async ({ page }, text: string) => {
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
