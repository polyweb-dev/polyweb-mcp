import type { KeyBalance } from "./keyBalances"

/**
 * Manual-entry eligibility per provider.
 *
 * A provider whose vendor reports a budget or a comparable percentage needs no
 * manual anchor, because the vendor headers supply its balance. Every provider
 * of the list therefore follows the one rule. Inject a replacement to extend
 * coverage to new providers.
 *
 * Parallel stays out: its prepaid USD balance comes from the OAuth Account API
 * (poll_oauth_balance_snapshot -> AUTHORITATIVE QuotaSnapshot -> latestQuota),
 * never from a manual seed. You.com stays out the same way: its keyed USD
 * balance comes from the vendor cents balance API
 * (GET /v1/billing/account_balance -> ESTIMATED QuotaSnapshot -> latestQuota),
 * and "you" holds no catalog budget record, so the backend offers no
 * manual_anchor pool for it either. Brave, Exa, Serper, and Keenable keep the
 * manual seed: Serper has no public balance API, so Set balance tracks it.
 * Tinyfish has no manual pool.
 */
export const MANUAL_ENTRY_PROVIDERS = ["brave", "exa", "serper", "keenable"]
const NO_MANUAL_POOL = new Set(["tinyfish", "scrapecreators"])

export function isManualQuotaEligible(providerId: string, budgetNotConfigured: boolean): boolean {
  if (!MANUAL_ENTRY_PROVIDERS.includes(providerId)) return false
  return budgetNotConfigured
}

/** Whether a vault key row in Key balances may open scoped Set balance. */
export function canSetKeyBalance(providerId: string, key: KeyBalance | null): boolean {
  if (key === null || key.authMode !== "api_key" || NO_MANUAL_POOL.has(providerId)) return false
  const b = key.balance
  return MANUAL_ENTRY_PROVIDERS.includes(providerId) || b?.source === "vendor_402" || (b?.manualAnchor === true && b.source === "manual_anchor")
}
