/** Pure view helpers of the Usage dashboard: provider filter options, metric formatting and view state. */
import type { CacheMetricsSnapshot } from "@/domains/cache"
import { formatCostTotal } from "@/domains/providers"
import type { ProjectOrder } from "@/domains/routing"
import type { ProjectUsage } from "@/domains/usage"
import type { SelectOption } from "@/shared/ui/select"
import { usageProviderLabel } from "./usageView"

type UsageMetric = "cost" | "calls" | "credits"
export const ALL_PROVIDERS = "all"

/** Load state of the optional project-wide cache metrics read for the current view. */
export type UsageCacheState =
  | { status: "ready"; data: CacheMetricsSnapshot }
  | { status: "loading" }
  | { status: "omitted" }

/** One metric amount; dollars drop binary addition noise first. */
export function formatMetric(value: number, metric: UsageMetric): string {
  if (metric === "cost") return formatCostTotal(Number(value.toPrecision(15)))
  return value.toLocaleString("en-US", { maximumFractionDigits: metric === "calls" ? 0 : 2 })
}

/** "All providers" first, then every known provider by name; the active filter always stays listed. */
function providerFilterOptions(providers: readonly string[], active: string): SelectOption[] {
  const ids = new Set(active === ALL_PROVIDERS ? providers : [...providers, active])
  const options = [...ids].map((id) => ({ value: id, label: usageProviderLabel(id) }))
  return [{ value: ALL_PROVIDERS, label: "All providers" }, ...options.sort((a, b) => a.label.localeCompare(b.label))]
}

/**
 * What the dashboard shows of its reads. Cache metrics are project-wide, so a
 * provider filter leaves them out of the per-provider figures.
 */
export function dashboardView({ usage, cache, order, provider }: {
  usage: ProjectUsage | null
  cache: UsageCacheState
  order: ProjectOrder | undefined
  provider: string | null
}) {
  const cacheState: UsageCacheState = provider === null ? cache : { status: "omitted" }
  const ordered = order === undefined ? [] : [...order.search.providers, ...order.fetch.providers].map((row) => row.provider)
  const used = usage?.byProvider.map((row) => row.provider) ?? []
  return {
    cacheState,
    providerOptions: providerFilterOptions([...ordered, ...used], provider ?? ALL_PROVIDERS),
  }
}
