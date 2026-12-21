import { expect } from "@playwright/test"
import { Then, When } from "./fixtures"
import { resetSystemCacheConfigGetCount, setStubbedSystemPermissions, systemCacheConfigGetCount } from "./backendStub"
import { USER_ID, setProjectStubAccount } from "./projectStub"

const escapeRegExp = (value: string): string => value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")

When("I select the {string} view tab", async ({ page }, label: string) => {
  const tab = page.getByRole("tab", { name: label, exact: true })
  await expect(tab).toBeVisible({ timeout: 15_000 })
  await tab.click()
  await expect(tab).toHaveAttribute("aria-selected", "true")
})

When("I choose the {string} usage window", async ({ page }, label: string) => {
  const option = page.getByRole("group", { name: "Usage time window", exact: true }).getByRole("button", { name: label, exact: true })
  await option.click()
  await expect(option).toHaveAttribute("aria-pressed", "true")
})

Then("the page URL query should include {string}", async ({ page }, fragment: string) => {
  const expected = new URLSearchParams(fragment)
  await expect(async () => {
    const actual = new URL(page.url()).searchParams
    for (const [key, value] of expected.entries()) expect(actual.get(key)).toBe(value)
  }).toPass({ timeout: 10_000 })
})

Then("the cache analytics summary shows {string}, {string}, and {string}", async ({ page }, hitRate: string, savings: string, speed: string) => {
  for (const text of [hitRate, savings, speed]) await expect(page.getByText(text, { exact: true }).first()).toBeVisible({ timeout: 15_000 })
})

Then("the cached entries table lists {string}", async ({ page }, entry: string) => {
  await expect(page.getByRole("table", { name: "Cached entries", exact: true })).toContainText(entry, { timeout: 15_000 })
})

When("I confirm deleting the cached entry {string}", async ({ page }, target: string) => {
  await page.getByRole("button", { name: `Delete ${target}`, exact: true }).click()
  const dialog = page.getByRole("dialog", { name: "Delete cached entry?", exact: true })
  await expect(dialog).toBeVisible()
  await dialog.getByRole("button", { name: "Delete entry", exact: true }).click()
  await expect(dialog).toHaveCount(0)
})

Then("the cached entries table no longer lists {string}", async ({ page }, entry: string) => {
  const table = page.getByRole("table", { name: "Cached entries", exact: true })
  await expect(table).toBeVisible({ timeout: 15_000 })
  await expect(table).not.toContainText(entry)
})

When("I choose cache setting {string} option {string}", async ({ page }, label: string, option: string) => {
  const control = page.getByRole("combobox", { name: label, exact: true })
  await expect(control).toBeVisible({ timeout: 15_000 })
  await control.click()
  await page.getByRole("option", { name: new RegExp(`^${escapeRegExp(option)}`) }).click()
})

When("I set cache setting {string} to {string}", async ({ page }, label: string, value: string) => {
  const input = page.getByRole("spinbutton", { name: label, exact: true })
  await expect(input).toBeVisible({ timeout: 15_000 })
  await input.fill(value)
})

Then("a single SettingsSaveBar shows {string}", async ({ page }, text: string) => {
  const bar = page.getByRole("region", { name: "Unsaved changes", exact: true })
  await expect(bar).toHaveCount(1)
  await expect(bar).toContainText(text)
  await expect(page.getByRole("button", { name: "Save changes", exact: true })).toHaveCount(1)
})

When("I save via the SettingsSaveBar", async ({ page }) => {
  const bar = page.getByRole("region", { name: "Unsaved changes", exact: true })
  await bar.getByRole("button", { name: "Save changes", exact: true }).click()
  await expect(bar).toHaveCount(0)
})

Then("project {word} cache settings show {string} and {string}", async ({ page }, _project: string, scope: string, ttl: string) => {
  await expect(page.getByRole("combobox", { name: "Cache scope", exact: true })).toContainText(scope)
  await expect(page.getByRole("spinbutton", { name: "Cache lifetime (seconds)", exact: true })).toHaveValue(ttl)
})

Then("the page explains that cache settings moved to Storage and Models", async ({ page }) => {
  const notice = page.getByRole("status", { name: "Cache settings moved", exact: true })
  await expect(notice).toContainText("retrieval policy, and capacity now live here in Storage")
  await expect(notice.getByRole("link", { name: "Models", exact: true })).toHaveAttribute("href", "/system/models")
  expect(new URL(page.url()).searchParams.get("migrated")).toBe("cache")
})

Then("the retrieval prerequisites show {string} and a disabled embedding model linked to Models", async ({ page }, vector: string) => {
  const prerequisites = page.getByRole("list", { name: "Retrieval prerequisites", exact: true })
  await expect(prerequisites.getByText(vector, { exact: true })).toBeVisible({ timeout: 15_000 })
  await expect(prerequisites.getByRole("link", { name: "Embedding model: Disabled. Open Models", exact: true })).toHaveAttribute("href", "/system/models")
})

When("I save the cache policy", async ({ page }) => {
  const pending = page.getByRole("region", { name: "Unsaved cache policy changes", exact: true })
  await expect(pending).toContainText("1 unsaved change")
  await pending.getByRole("button", { name: "Save cache policy", exact: true }).click()
  await expect(pending).toHaveCount(0)
})

When("a non-admin member visits {string}", async ({ page }, path: string) => {
  setProjectStubAccount("member@example.com", [], USER_ID)
  setStubbedSystemPermissions([])
  resetSystemCacheConfigGetCount()
  await page.goto(path)
})

Then("the member is redirected away from {string} without system cache controls", async ({ page }, forbiddenPath: string) => {
  const settingsEntry = page.getByRole("link", { name: /^Settings(,|$)/ })
  await expect(settingsEntry).toBeVisible({ timeout: 15_000 })
  await expect(async () => {
    const pathname = new URL(page.url()).pathname
    expect(pathname).not.toBe(forbiddenPath)
    expect(pathname).toMatch(/^\/(projects|p\/[0-9a-f-]+)$/)
  }).toPass({ timeout: 10_000 })
  await expect(page.getByRole("link", { name: "Cache", exact: true })).toHaveCount(0)
  await expect(page.getByRole("link", { name: "Storage", exact: true })).toHaveCount(0)
  await expect(page.getByRole("region", { name: "Cache retrieval policy", exact: true })).toHaveCount(0)
  await expect(page.getByRole("button", { name: "Save changes", exact: true })).toHaveCount(0)
  expect(systemCacheConfigGetCount()).toBe(0)
})
