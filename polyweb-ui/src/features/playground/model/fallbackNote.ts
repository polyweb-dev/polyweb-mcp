import type { SearchResponse } from "@/domains/execution"

const FELL_THROUGH = new Set(["failed", "rate_limited"])

/**
 * Providers the route tried and passed over before the answer, as one short
 * line ("Exa (rate limited), Brave"), or null when the first try answered.
 * It reads only the waterfall the response already carries.
 */
export function fallbackNote(search: Pick<SearchResponse, "waterfall" | "selectedProviderId">): string | null {
  if (search.selectedProviderId === "aggregated") return null
  const passed = search.waterfall.filter((item) => FELL_THROUGH.has(item.status) && item.providerId !== search.selectedProviderId)
  if (passed.length === 0) return null
  return passed.map((item) => item.status === "rate_limited" ? `${item.providerName} (rate limited)` : item.providerName).join(", ")
}
