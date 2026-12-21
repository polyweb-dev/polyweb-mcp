import { expect } from "@playwright/test"
import { Given, Then, When } from "./fixtures"
import { chooseOption } from "./providerConfigUi"
import { openVaultPoolDialog } from "./vault.steps"

Given("Alpha has a Tavily pool for Search and Fetch", async ({ page }) => {
  await page.route(/\/api\/v1\/projects\/[^/]+\/providers$/, (route) =>
    route.fulfill({ json: { providers: ["tavily", "keenable"].map((provider) => ({
      provider_type: provider, capability: ["search", "fetch"], kill_switch: false,
      system_enabled_operations: ["search", "fetch"], effective_operations: ["search", "fetch"],
      call_cost_usd: { search: provider === "keenable" ? 0 : "0.008", fetch: 0 },
      keyless_call_cost_usd: provider === "keenable" ? { search: 0, fetch: 0 } : {},
      credentials: [], bindings: [],
    })) } }))
  await page.goto("/account/keys")
  await page.getByRole("button", { name: "Add key", exact: true }).first().click()
  const key = page.getByRole("dialog", { name: "Add key" })
  await chooseOption(key, "Provider", "Tavily")
  await key.getByLabel("Label", { exact: true }).fill("Alpha Tavily")
  await key.getByLabel("API key", { exact: true }).fill("fake-tavily-key")
  await key.getByRole("button", { name: "Add key", exact: true }).click()
  await expect(key).toBeHidden()
  const pool = await openVaultPoolDialog(page, "Alpha Tavily")
  await chooseOption(pool, "Project", "Alpha")
  const nameField = pool.getByLabel("Name", { exact: true })
  if ((await nameField.count()) > 0) await nameField.fill("Alpha Tavily pool")
  await expect(pool.getByRole("checkbox", { name: "Search", exact: true })).toBeChecked()
  await expect(pool.getByRole("checkbox", { name: "Fetch", exact: true })).toBeChecked()
  await pool.getByRole("button", { name: "Share key", exact: true }).click()
  await expect(pool).toBeHidden()
})

When("I move Keenable to the top of the Search order", async ({ page }) => {
  await page.getByRole("button", { name: "Move Keenable priority up" }).click()
  await expect(page.getByRole("table", { name: "Search provider order" }).locator("tbody tr").first()).toContainText("Keenable")
  await expect(page.getByRole("combobox", { name: "Order by" })).toContainText("Custom")
})

Then("the Fetch order remains unchanged", async ({ page }) => {
  await page.getByRole("tab", { name: /^Fetch/ }).click()
  await expect(page.getByRole("tabpanel")).toHaveCount(1)
  const fetchPanel = page.getByRole("tabpanel", { name: /^Fetch/ })
  await expect(fetchPanel.getByRole("table", { name: "Fetch provider order" }).locator("tbody tr").first()).toContainText("Tavily")
})

When("I turn off Tavily Search", async ({ page }) => {
  await page.getByRole("tab", { name: /^Search/ }).click()
  await expect(page.getByRole("tabpanel")).toHaveCount(1)
  const searchPanel = page.getByRole("tabpanel", { name: /^Search/ })
  // Turning an operation off happens at once and offers Undo in a toast.
  await searchPanel.getByRole("switch", { name: "Use Tavily for Search" }).click()
  const toast = page.getByRole("status").filter({ hasText: "Search turned off for Tavily" })
  await expect(toast).toBeVisible()
  await expect(toast.getByRole("button", { name: "Undo", exact: true })).toBeVisible()
  await expect(searchPanel.getByRole("switch", { name: "Use Tavily for Search" })).not.toBeChecked()
})

When("I reload the Providers page", async ({ page }) => {
  await page.reload()
})

Then("Tavily serves Fetch but not Search", async ({ page }) => {
  const search = page.getByRole("table", { name: "Search provider order" })
  const tavilySearchRow = search.getByRole("row", { name: /Tavily/ })
  await expect(tavilySearchRow).toBeVisible()
  await expect(tavilySearchRow).toHaveAttribute("data-disabled", "true")
  await expect(tavilySearchRow.getByLabel("Not in dispatch order")).toHaveText("—")
  await expect(tavilySearchRow.getByRole("switch", { name: "Use Tavily for Search" })).not.toBeChecked()
  await expect(page.getByText("Not in this order:")).toHaveCount(0)
  await page.getByRole("tab", { name: /^Fetch/ }).click()
  await expect(page.getByRole("tabpanel")).toHaveCount(1)
  const fetchPanel = page.getByRole("tabpanel", { name: /^Fetch/ })
  const tavilyFetchRow = fetchPanel.getByRole("table", { name: "Fetch provider order" }).getByRole("row", { name: /Tavily/ })
  await expect(tavilyFetchRow).toBeVisible()
  await expect(tavilyFetchRow.getByRole("switch", { name: "Use Tavily for Fetch" })).toBeChecked()
})
