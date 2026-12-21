import { expect } from "@playwright/test"
import { Given, When, Then } from "./fixtures"

/**
 * C4 URL routing — sidebar workspace navigation (REWRITTEN, Red phase).
 *
 * Blessed churn (NOT weakening): the pre-C4 no-router/button-only pins are
 * VOID. Sidebar nav is router links (NavLink), not buttons:
 *   - `getByRole("button")` -> `getByRole("link")` for sidebar nav;
 *   - navigation changes the URL (route table in App.tsx).
 *
 * The legacy "header tab" phrasing is kept as an alias so pre-C4 features
 * (routing, tab-unification, settings, activity, visual) still resolve —
 * they now assert the link contract and go Red until the router lands.
 * New C4 scenarios should prefer the explicit "sidebar link" phrasing.
 * URL-path assertions live in url-routing.steps.ts.
 */

Given("I navigate to the web application", async ({ page }) => {
  await page.goto("/")
  await expect(page.getByText("Polyweb", { exact: true })).toBeVisible()
})

When("I select the {string} header tab", async ({ page }, tabLabel: string) => {
  await followSidebarLink(page, tabLabel)
})

When("I follow the {string} sidebar link", async ({ page }, label: string) => {
  await followSidebarLink(page, label)
})

/** Links that live in the Settings area's navigation, not the project one. */
const SETTINGS_AREA_LINKS = new Set([
  "Account",
  "Provider keys",
  "Provider catalog",
  "Quotas",
  "Models",
  "Storage",
  "Cache",
  "Updates",
])

type Page = import("@playwright/test").Page
type Locator = import("@playwright/test").Locator

/**
 * The sidebar body: the desktop sidebar, or the mobile "Navigation" drawer
 * once opened. The sidebar has two modes — project navigation with a
 * "Settings" entry at its foot, and the Settings area with a "Back to …" link —
 * so wait for either mode's anchor, or the mobile drawer trigger.
 */
async function sidebarBody(page: Page): Promise<Locator> {
  const anchor = page.getByRole("link", { name: /^(Settings|Back to )/ })
  const openNavigation = page.getByRole("button", { name: "Open navigation", exact: true })
  await expect(anchor.or(openNavigation).first()).toBeVisible({ timeout: 15_000 })
  if (await anchor.first().isVisible()) return page.locator("body")
  await openNavigation.click()
  return page.getByRole("dialog", { name: "Navigation" })
}

/**
 * Follow a sidebar link by its label. Settings-area pages (account, keys,
 * system administration) are reached through the "Settings" entry first;
 * permission-gated links appear once system access has loaded (U1).
 */
async function followSidebarLink(page: Page, label: string) {
  let body = await sidebarBody(page)
  if (SETTINGS_AREA_LINKS.has(label)) {
    const settingsNav = body.getByRole("navigation", { name: "Settings", exact: true })
    if (!(await settingsNav.isVisible())) {
      await body.getByRole("link", { name: /^Settings(,|$)/ }).click()
      await expect(page.getByRole("navigation", { name: "Settings", exact: true }).or(
        page.getByRole("button", { name: "Open navigation", exact: true })
      ).first()).toBeVisible()
      body = await sidebarBody(page)
    }
    await body.getByRole("navigation", { name: "Settings", exact: true })
      .getByRole("link", { name: new RegExp(`^${label}(,|$)`) }).click()
    return
  }
  await body.getByRole("link", { name: label, exact: true }).click()
}

Then("I should see the {string} heading", async ({ page }, heading: string) => {
  await expect(page.getByRole("heading", { name: heading, exact: true })).toBeVisible()
})
