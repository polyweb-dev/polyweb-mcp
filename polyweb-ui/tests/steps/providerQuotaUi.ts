import { expect, type Locator, type Page } from "@playwright/test"

const PROVIDER_IDS: Record<string, string> = { "brave search": "brave" }

/** The provider's row group inside the Key balances table: the provider row and its key rows. */
export function providerQuotaSurface(page: Page, provider: string): Locator {
  const id = PROVIDER_IDS[provider.toLowerCase()] ?? provider.toLowerCase()
  return page.getByRole("table", { name: "Key balances", exact: true }).locator(`tbody tr[data-provider="${id}"]`)
}

/** The visible text of a provider's row group, whitespace collapsed. */
async function surfaceText(surface: Locator): Promise<string> {
  return (await surface.allInnerTexts()).join(" ").replace(/\s+/g, " ")
}

/** Polls the row group text: a provider spans several rows, so one-element text matchers do not apply. */
export async function expectSurfaceText(surface: Locator, text: string | RegExp, shown = true): Promise<void> {
  await expect(surface.first()).toBeVisible()
  const matches = (value: string) => (typeof text === "string" ? value.includes(text) : text.test(value))
  await expect.poll(async () => matches(await surfaceText(surface))).toBe(shown)
}

/** The hover text of the row group's balance cells: source, value, notes, and exact time. */
export async function expectBalanceHover(surface: Locator, text: string): Promise<void> {
  await expect.poll(async () => {
    const titles = await surface.locator('td[data-label="Balance"] [title], td[data-label="Provider"] [title]').evaluateAll((nodes) => nodes.map((node) => node.getAttribute("title") ?? ""))
    return titles.join("\n")
  }).toContain(text)
}
