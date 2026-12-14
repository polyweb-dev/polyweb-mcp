import type { Locator, Page } from "@playwright/test"

function displayName(provider: string): string {
  return provider.toLowerCase() === "brave" ? "Brave Search" : provider
}

/** The provider's measurable card under Allowance left. */
export function providerQuotaCard(page: Page, provider: string): Locator {
  const name = displayName(provider)
  return page.locator("article").filter({
    has: page.getByRole("heading", { name, exact: true }),
  })
}

/** The provider's row inside the Key balances table. */
export function providerKeyBalanceRow(page: Page, provider: string): Locator {
  const name = displayName(provider)
  return page
    .getByRole("table", { name: "Key balances", exact: true })
    .locator("tbody tr")
    .filter({ has: page.locator("td.fs-cell-strong").getByText(name, { exact: true }) })
}

/** The provider's measurable card when present, else its Key balances row. */
export function providerQuotaSurface(page: Page, provider: string): Locator {
  return providerQuotaCard(page, provider).or(providerKeyBalanceRow(page, provider)).first()
}
