import type { SearchResponse } from "@/domains/execution"

const FELL_THROUGH = new Set(["failed", "rate_limited"])

/** A try that failed or was rate limited, other than the one that answered. */
function passedOver(item: SearchResponse["waterfall"][number], selected: string): boolean {
  return FELL_THROUGH.has(item.status) && item.providerId !== selected
}

/**
 * Providers the route tried and passed over before the answer, as one short
 * line ("Exa (rate limited), Brave"), or null when the first try answered.
 * It reads only the waterfall the response already carries. A provider tried
 * more than once is named once. Fanout asks providers side by side, so even
 * one survivor (`participatingProviders` set) is not a fallback.
 */
export function fallbackNote(
  search: Pick<SearchResponse, "waterfall" | "selectedProviderId" | "participatingProviders">
): string | null {
  if (search.selectedProviderId === "aggregated") return null
  if ((search.participatingProviders?.length ?? 0) > 0) return null
  const passed = new Map<string, string>()
  for (const item of search.waterfall) {
    if (!passedOver(item, search.selectedProviderId) || passed.has(item.providerId)) continue
    passed.set(item.providerId, item.status === "rate_limited" ? `${item.providerName} (rate limited)` : item.providerName)
  }
  return passed.size === 0 ? null : [...passed.values()].join(", ")
}
