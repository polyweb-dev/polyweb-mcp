import { expect } from "@playwright/test"
import type { Locator, Page } from "@playwright/test"
import { Given, Then, When } from "./fixtures"
import { chooseOption, consoleCarrying, requestsCarrying, secretLeaks } from "./providerConfigUi"
import { approveVaultOAuth, seedVaultBalance } from "./vaultStub"

When("I open Provider keys", async ({ page }) => {
  await page.goto("/account/keys")
  await expect(page.getByRole("heading", { name: "Provider keys" })).toBeVisible()
})

When("I add a Brave Search vault key labelled {string} with a fake secret", async ({ page }, label: string) => {
  if (new URL(page.url()).pathname !== "/account/keys") {
    await page.goto("/account/keys")
  }
  await expect(page.getByRole("heading", { name: "Provider keys" })).toBeVisible()
  await page.getByRole("button", { name: "Add key", exact: true }).first().click()
  const dialog = page.getByRole("dialog", { name: "Add key" })
  await chooseOption(dialog, "Provider", "Brave Search")
  await dialog.getByLabel("Label", { exact: true }).fill(label)
  await dialog.getByLabel("API key", { exact: true }).fill("fake-brave-api-key")
  await dialog.getByRole("button", { name: "Add key", exact: true }).click()
  await expect(dialog).toBeHidden()
  await expect(page.getByRole("row").filter({ hasText: label })).toBeVisible()
})

/** Label of the most recently created pool (create-mode has no Name field; the label defaults to the project name). */
let createdPoolLabel = ""
/** Key label owning the most recently created pool (for expanding its pools table). */
let createdPoolKeyLabel = ""

/** Actual label of the last pool created through the shared pool helper. */
export function lastCreatedPoolLabel(): string {
  return createdPoolLabel
}

/** Key label of the last pool created through the shared pool helper. */
export function lastCreatedPoolKeyLabel(): string {
  return createdPoolKeyLabel
}

/** "Share with a project" is an action in the key's portaled popup, not an inline row button. */
export async function openVaultPoolDialog(page: Page, keyLabel: string): Promise<Locator> {
  if (new URL(page.url()).pathname !== "/account/keys") {
    await page.goto("/account/keys")
  }
  await expect(page.getByRole("heading", { name: "Provider keys" })).toBeVisible()
  await page.getByRole("button", { name: `Actions for ${keyLabel}`, exact: true }).click()
  await page.locator('[data-slot="popover-content"]').getByRole("button", { name: "Share with a project", exact: true }).click()
  const dialog = page.getByRole("dialog", { name: /^Share .+ key with a project$/ })
  await expect(dialog).toBeVisible()
  return dialog
}

When("I create a Search pool {string} for project Alpha on key {string}", async ({ page }, pool: string, key: string) => {
  const dialog = await openVaultPoolDialog(page, key)
  await chooseOption(dialog, "Project", "Alpha")
  // Create-mode renders no Name field (label defaults to the project
  // name); fill it only when present and record the actual created label.
  createdPoolLabel = "Alpha"
  createdPoolKeyLabel = key
  const nameField = dialog.getByLabel("Name", { exact: true })
  if ((await nameField.count()) > 0) {
    await nameField.fill(pool)
    createdPoolLabel = pool
  }
  await expect(dialog.getByRole("checkbox", { name: "Search", exact: true })).toBeChecked()
  const created = page.waitForResponse((response) => response.request().method() === "POST" &&
    /^\/api\/v1\/account\/vault\/keys\/[^/]+\/pools$/.test(new URL(response.url()).pathname))
  await dialog.getByRole("button", { name: "Share key", exact: true }).click()
  const response = await created
  expect(response.ok()).toBe(true)
  createdPoolLabel = (await response.json()).label
  await expect(dialog).toBeHidden()
  await expect(page.getByRole("row").filter({ hasText: key })).toBeVisible()
})

When("I create a Search pool for project Alpha on key {string}", async ({ page }, key: string) => {
  const dialog = await openVaultPoolDialog(page, key)
  await chooseOption(dialog, "Project", "Alpha")
  createdPoolLabel = "Alpha"
  createdPoolKeyLabel = key
  const nameField = dialog.getByLabel("Name", { exact: true })
  if ((await nameField.count()) > 0) {
    await nameField.fill("Alpha Search")
    createdPoolLabel = "Alpha Search"
  }
  await expect(dialog.getByRole("checkbox", { name: "Search", exact: true })).toBeChecked()
  const created = page.waitForResponse((response) => response.request().method() === "POST" &&
    /^\/api\/v1\/account\/vault\/keys\/[^/]+\/pools$/.test(new URL(response.url()).pathname))
  await dialog.getByRole("button", { name: "Share key", exact: true }).click()
  const response = await created
  expect(response.ok()).toBe(true)
  createdPoolLabel = (await response.json()).label
  await expect(dialog).toBeHidden()
  await expect(page.getByRole("row").filter({ hasText: key })).toBeVisible()
})

Then("the Search provider order shows {string} for {string}", async ({ page }, pool: string, provider: string) => {
  const row = page.getByRole("table", { name: "Search provider order" }).getByRole("row").filter({ hasText: provider })
  const expectedPool = lastCreatedPoolLabel() || pool
  await expect(row.locator(`[title*="Pool: ${expectedPool}"]`)).toBeVisible()
  await expect(row.getByRole("switch", { name: `Use ${provider} for Search` })).toHaveAttribute("aria-checked", "true")
})

Then("the fake vault secret is sent once and is not exposed in the browser", async ({ page }) => {
  const secret = "fake-brave-api-key"
  const requests = requestsCarrying(secret)
  expect(requests).toHaveLength(1)
  expect(requests[0]).toMatchObject({ method: "POST", url: expect.stringContaining("/api/v1/account/vault/keys") })
  expect(await secretLeaks(page, secret)).toEqual([])
  expect(consoleCarrying(secret)).toEqual([])
})

Given("Search has a keyed provider and keyless Keenable", async ({ page }) => {
  await page.goto("/account/keys")
  await expect(page.getByRole("heading", { name: "Provider keys" })).toBeVisible()
  await page.getByRole("button", { name: "Add key", exact: true }).first().click()
  const dialog = page.getByRole("dialog", { name: "Add key" })
  await chooseOption(dialog, "Provider", "Brave Search")
  await dialog.getByLabel("Label", { exact: true }).fill("Alpha Brave")
  await dialog.getByLabel("API key", { exact: true }).fill("fake-brave-api-key")
  await dialog.getByRole("button", { name: "Add key", exact: true }).click()
  await expect(dialog).toBeHidden()
  const pool = await openVaultPoolDialog(page, "Alpha Brave")
  await chooseOption(pool, "Project", "Alpha")
  const nameField = pool.getByLabel("Name", { exact: true })
  if ((await nameField.count()) > 0) await nameField.fill("Alpha Search")
  await pool.getByRole("button", { name: "Share key", exact: true }).click()
  await expect(pool).toBeHidden()
})

When("I order Search providers by Free first", async ({ page }) => {
  await expect(page.getByRole("table", { name: "Search provider order" }).locator("tbody tr").first()).toContainText("Brave Search")
  await page.getByRole("combobox", { name: "Order by" }).click()
  await page.getByRole("option", { name: /Free first/ }).click()
})

Then("keyless Keenable is first in the Search order", async ({ page }) => {
  const row = page.getByRole("table", { name: "Search provider order" }).locator("tbody tr").first()
  await expect(row).toContainText("Keenable")
  await expect(row).toContainText("No key needed")
})

When("I add a Parallel API key labelled {string} with its balance connection", async ({ page }, label: string) => {
  await page.getByRole("button", { name: "Add key", exact: true }).first().click()
  const dialog = page.getByRole("dialog", { name: "Add key" })
  await chooseOption(dialog, "Provider", "Parallel")
  // Parallel calls need the API key; OAuth is only the optional balance connection.
  await expect(dialog.getByRole("combobox", { name: "Authentication" })).toHaveCount(0)
  await expect(dialog.getByRole("checkbox", { name: "Connect your Parallel account to show the balance" })).toBeChecked()
  await dialog.getByLabel("Label", { exact: true }).fill(label)
  await dialog.getByLabel("API key", { exact: true }).fill("par-test-key")
  await dialog.getByRole("button", { name: "Add key and connect", exact: true }).click()
})

Then("the vault OAuth dialog shows the verification code and link", async ({ page }) => {
  const dialog = page.getByRole("dialog", { name: "Connect Parallel" })
  await expect(dialog.getByText("WXYZ-1234")).toBeVisible()
  await expect(dialog.getByRole("link", { name: "Open the Parallel verification page" })).toHaveAttribute("href", "https://parallel.example/device")
  await expect(dialog.getByRole("status")).toHaveText("Waiting for approval")
})

When("Parallel approves vault key {string}", async ({}, label: string) => {
  approveVaultOAuth(label)
})

Then("the vault key {string} shows its balance connected", async ({ page }, label: string) => {
  await expect(page.getByRole("dialog", { name: "Connect Parallel" })).toBeHidden()
  const row = page.getByRole("row").filter({ has: page.getByRole("button", { name: `Actions for ${label}`, exact: true }) })
  await expect(row.getByText("Balance connected")).toBeVisible()
  await expect(page.getByRole("button", { name: `Actions for ${label} balance` })).toHaveCount(0)
})

Given("the Brave key {string} reports {string} USD remaining", async ({}, label: string, remaining: string) => {
  seedVaultBalance("brave", label, remaining, "USD")
})

Then("the Brave key balance shows {string} and {string}", async ({ page }, label: string, balance: string) => {
  const row = page.getByRole("table", { name: "Key balances" }).getByRole("row").filter({ hasText: label })
  await expect(row).toContainText(label)
  await expect(row).toContainText(balance)
})
