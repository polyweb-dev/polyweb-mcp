import { expect } from "@playwright/test"
import { Then, When } from "./fixtures"
import { ALPHA_PROJECT_ID } from "./projectActivityStub"
import { setProjectStubAccount, setProjectStubSystemAdmin } from "./projectStub"
import { chooseOption } from "./providerConfigUi"
import { openVaultPoolDialog } from "./vault.steps"

When("I visit project Alpha and open Provider keys", async ({ page }) => {
  await page.goto(`/p/${ALPHA_PROJECT_ID}`)
  await expect(page.getByRole("heading", { name: "Alpha" })).toBeVisible()
  await page.getByRole("link", { name: "Settings", exact: true }).click()
  await page.getByRole("link", { name: "Provider keys", exact: true }).click()
  await expect(page.getByRole("heading", { name: "Provider keys" })).toBeVisible()
})

When("I onboard a ScrapeCreators vault key labelled {string} and share it with project Alpha", async ({ page }, label: string) => {
  await page.getByRole("button", { name: "Add key", exact: true }).first().click()
  const addDialog = page.getByRole("dialog", { name: "Add key" })
  await chooseOption(addDialog, "Provider", "ScrapeCreators")
  await addDialog.getByLabel("Label", { exact: true }).fill(label)
  await addDialog.getByLabel("API key", { exact: true }).fill("sc_mock_fake_key_123456")
  await addDialog.getByRole("button", { name: "Add key", exact: true }).click()
  await expect(addDialog).toBeHidden()
  const keyRow = page.getByRole("row").filter({ hasText: label })
  await expect(keyRow).toBeVisible()
  await expect(keyRow.getByTestId("provider-logo-scrapecreators")).toBeVisible()

  const shareDialog = await openVaultPoolDialog(page, label)
  await expect(shareDialog.getByTestId("provider-logo-scrapecreators")).toBeVisible()
  await chooseOption(shareDialog, "Project", "Alpha")
  await expect(shareDialog.getByRole("checkbox", { name: "Search", exact: true })).toBeChecked()
  await expect(shareDialog.getByRole("checkbox", { name: "Fetch", exact: true })).toBeChecked()
  await shareDialog.getByRole("button", { name: "Share key", exact: true }).click()
  await expect(shareDialog).toBeHidden()
})

When("I return to project Alpha via the Back to project link", async ({ page }) => {
  const backLink = page.getByRole("link", { name: "Back to Alpha" })
  await expect(backLink).toBeVisible()
  await backLink.click()
  await expect(page).toHaveURL(new RegExp(`/p/${ALPHA_PROJECT_ID}$`))
})

Then("ScrapeCreators appears with its official logo in both Search and Fetch provider orders", async ({ page }) => {
  const searchTable = page.getByRole("table", { name: "Search provider order" })
  const searchRow = searchTable.getByRole("row", { name: /ScrapeCreators/ })
  await expect(searchRow).toBeVisible()
  await expect(searchRow.getByTestId("provider-logo-scrapecreators")).toBeVisible()

  await page.getByRole("tab", { name: /^Fetch/ }).click()
  const fetchPanel = page.getByRole("tabpanel", { name: /^Fetch/ })
  const fetchRow = fetchPanel.getByRole("table", { name: "Fetch provider order" }).getByRole("row", { name: /ScrapeCreators/ })
  await expect(fetchRow).toBeVisible()
  await expect(fetchRow.getByTestId("provider-logo-scrapecreators")).toBeVisible()
})

When("I open the Playground of project Alpha", async ({ page }) => {
  await page.getByRole("navigation", { name: "Project" }).getByRole("link", { name: "Playground", exact: true }).click()
  await expect(page.getByRole("heading", { name: "Playground" })).toBeVisible()
})

Then("ScrapeCreators is selectable in Playground Search and Fetch and pasting an Instagram profile URL selects Profile", async ({ page }) => {
  const searchPicker = page.getByTestId("playground-search-provider")
  await expect(searchPicker).toBeVisible()
  await searchPicker.click()
  await expect(page.getByRole("option", { name: "ScrapeCreators" })).toBeVisible()
  await page.keyboard.press("Escape")

  await page.getByRole("tab", { name: "Fetch", exact: true }).click()
  const fetchPicker = page.getByTestId("playground-fetch-provider")
  await fetchPicker.click()
  await page.getByRole("option", { name: "ScrapeCreators" }).click()
  await expect(page.getByTestId("scrapecreators-controls")).toBeVisible()

  const urlInput = page.getByLabel("URL to fetch", { exact: true })
  await urlInput.fill("https://www.instagram.com/instagram/")
  await expect(page.getByRole("combobox", { name: "ScrapeCreators platform" })).toContainText("Instagram")
  await expect(page.getByRole("combobox", { name: "ScrapeCreators resource" })).toContainText("Profile")
})

When("I save a custom Search order with Keenable above ScrapeCreators", async ({ page }) => {
  const table = page.getByRole("table", { name: "Search provider order" })
  await expect(table.locator("tbody tr").first()).toContainText("ScrapeCreators")
  await page.getByRole("button", { name: "Move Keenable priority up" }).click()
  await expect(table.locator("tbody tr").first()).toContainText("Keenable")
  await expect(table.locator("tbody tr").nth(1)).toContainText("ScrapeCreators")
})

When("I toggle ScrapeCreators globally off in Provider catalog and see the canonical toast", async ({ page }) => {
  await page.getByRole("link", { name: "Settings", exact: true }).click()
  await page.getByRole("link", { name: "Provider catalog", exact: true }).click()
  const sw = page.getByRole("switch", { name: "ScrapeCreators global routing", exact: true })
  await expect(sw).toHaveAttribute("aria-checked", "true")
  await sw.click()
  await expect(sw).toHaveAttribute("aria-checked", "false")
  await expect(page.getByRole("status").filter({ hasText: "Disabled ScrapeCreators" })).toBeVisible()
})

Then("project Alpha Providers shows ScrapeCreators disabled by system with admin link and no mid-word wrap", async ({ page }) => {
  await page.getByRole("link", { name: "Back to Alpha" }).click()
  await page.getByRole("navigation", { name: "Project" }).getByRole("link", { name: "Providers", exact: true }).click()
  const table = page.getByRole("table", { name: "Search provider order" })
  const row = table.getByRole("row", { name: /ScrapeCreators/ })
  await expect(row).toBeVisible()
  await expect(row).toHaveAttribute("data-disabled", "true")
  await expect(row.getByText("Disabled by system")).toBeVisible()
  const link = row.getByRole("link", { name: "Turn on in System Providers" })
  await expect(link).toBeVisible()
  await expect(link).toHaveAttribute("href", "/system/providers")
  // Verify the provider name stays on one line without mid-word wrapping.
  const nameEl = row.getByText("ScrapeCreators", { exact: true })
  const lineHeight = await nameEl.evaluate((el) => {
    const style = window.getComputedStyle(el)
    const rect = el.getBoundingClientRect()
    return { whiteSpace: style.whiteSpace, height: rect.height }
  })
  expect(lineHeight.whiteSpace).toBe("nowrap")
  expect(lineHeight.height).toBeLessThan(30)
})

Then("Provider keys shows ScrapeCreators disabled by system on key {string}", async ({ page }, label: string) => {
  await page.getByRole("link", { name: "Settings", exact: true }).click()
  await page.getByRole("link", { name: "Provider keys", exact: true }).click()
  const row = page.getByRole("row").filter({ hasText: label })
  await expect(row).toBeVisible()
  await expect(row.getByText("Disabled by system")).toBeVisible()
})

Then("project Alpha Playground omits ScrapeCreators from pickers and explains why", async ({ page }) => {
  await page.getByRole("link", { name: "Back to Alpha" }).click()
  await page.getByRole("navigation", { name: "Project" }).getByRole("link", { name: "Playground", exact: true }).click()
  const notice = page.getByTestId("playground-system-disabled-notice")
  await expect(notice).toBeVisible()
  await expect(notice).toContainText("ScrapeCreators is turned off in Provider catalog")
  await expect(notice.getByRole("link", { name: "Turn on in System Providers" })).toHaveAttribute("href", "/system/providers")

  await page.getByTestId("playground-search-provider").click()
  const options = await page.getByRole("listbox").getByRole("option").allTextContents()
  expect(options).not.toContain("ScrapeCreators")
  await page.keyboard.press("Escape")
})

Then("a non-admin member on project Alpha Providers sees no System Providers link for ScrapeCreators", async ({ page }) => {
  setProjectStubAccount("member@example.com", [])
  await page.goto(`/p/${ALPHA_PROJECT_ID}/providers`)
  const row = page.getByRole("table", { name: "Search provider order" }).getByRole("row", { name: /ScrapeCreators/ })
  await expect(row).toBeVisible()
  await expect(row.getByText("Disabled by system")).toBeVisible()
  await expect(row.getByRole("link", { name: "Turn on in System Providers" })).toHaveCount(0)
})

When("I restore admin access and toggle ScrapeCreators globally on in Provider catalog", async ({ page }) => {
  setProjectStubSystemAdmin()
  await page.goto("/system/providers")
  const sw = page.getByRole("switch", { name: "ScrapeCreators global routing", exact: true })
  await expect(sw).toHaveAttribute("aria-checked", "false")
  await sw.click()
  await expect(sw).toHaveAttribute("aria-checked", "true")
  await expect(page.getByRole("status").filter({ hasText: "Enabled ScrapeCreators" })).toBeVisible()
})

Then("project Alpha Providers restores ScrapeCreators in the saved custom Search order", async ({ page }) => {
  await page.getByRole("link", { name: "Back to Alpha" }).click()
  await page.getByRole("navigation", { name: "Project" }).getByRole("link", { name: "Providers", exact: true }).click()
  const table = page.getByRole("table", { name: "Search provider order" })
  await expect(table.locator("tbody tr").first()).toContainText("Keenable")
  const scRow = table.locator("tbody tr").nth(1)
  await expect(scRow).toContainText("ScrapeCreators")
  await expect(scRow).not.toHaveAttribute("data-disabled", "true")
  await expect(scRow.getByText("Disabled by system")).toHaveCount(0)
})
