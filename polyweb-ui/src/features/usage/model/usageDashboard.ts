/** Pure view helpers of the unified Usage dashboard: the metric toggle, timeline join and labels. */
import type { CacheMetricsSnapshot, CacheTimeBucket } from "@/domains/cache"
import { formatCostTotal } from "@/domains/providers"
import type { ProjectOrder } from "@/domains/routing"
import type { ProjectUsage, UsageFigures, UsageSummary, UsageTimeBucket } from "@/domains/usage"
import type { SelectOption } from "@/shared/ui/select"
import { usageProviderLabel } from "./usageView"

export const USAGE_METRICS = ["cost", "calls", "credits"] as const
export type UsageMetric = (typeof USAGE_METRICS)[number]
export const USAGE_METRIC_LABELS: Readonly<Record<UsageMetric, string>> = { cost: "Cost", calls: "Calls", credits: "Credits" }
/** Bar color of each metric; cache-served traffic and savings always use seafoam. */
export const USAGE_METRIC_TONES: Readonly<Record<UsageMetric, string>> = {
  cost: "var(--signal-ink)", calls: "var(--signal-ink)", credits: "var(--accent-gold)",
}
export const ALL_PROVIDERS = "all"

/** Load state of the optional project-wide cache metrics read for the current view. */
export type UsageCacheState =
  | { status: "ready"; data: CacheMetricsSnapshot }
  | { status: "loading" }
  | { status: "omitted" }

export const metricValue = (figures: UsageFigures, metric: UsageMetric): number =>
  metric === "cost" ? figures.costUsd : metric === "calls" ? figures.calls : figures.credits

/** One metric amount; dollars drop binary addition noise first. */
export function formatMetric(value: number, metric: UsageMetric): string {
  if (metric === "cost") return formatCostTotal(Number(value.toPrecision(15)))
  return value.toLocaleString("en-US", { maximumFractionDigits: metric === "calls" ? 0 : 2 })
}

export const shareOf = (value: number, total: number): number => (total > 0 ? value / total : 0)
/** Rows ranked by the active metric's amount, largest first; ties by calls, then by name. */
export function rankByMetric<T extends { calls: number }>(rows: readonly T[], amount: (row: T) => number, name: (row: T) => string): T[] {
  return [...rows].sort((a, b) => amount(b) - amount(a) || b.calls - a.calls || name(a).localeCompare(name(b)))
}

/** Width of a share bar: none for a zero share, else at least a visible 1% sliver and at most full. */
export const shareBarWidth = (share: number): string => (share > 0 ? `${Math.min(100, Math.max(1, share * 100))}%` : "0%")
const count = (n: number, noun: string): string => `${n.toLocaleString("en-US")} ${noun}${n === 1 ? "" : "s"}`

/** The quiet line under the headline figure: what else the window holds. */
export function headlineDetail(summary: UsageSummary, providers: number, metric: UsageMetric): string {
  const parts = [count(summary.calls, "live call"), count(providers, "provider")]
  if (metric !== "cost") parts.push(`${formatMetric(summary.costUsd, "cost")} spent`)
  if (metric === "cost" && summary.costEstimated) parts.push("partly estimated from catalog prices")
  if (metric === "cost" && summary.unpricedCalls > 0) parts.push(`${count(summary.unpricedCalls, "call")} without a known price`)
  if (summary.retryCount > 0) parts.push(`${summary.retryCount.toLocaleString("en-US")} ${summary.retryCount === 1 ? "retry" : "retries"}`)
  if (summary.pendingMetering.count > 0) parts.push(`${summary.pendingMetering.count.toLocaleString("en-US")} pending metering`)
  return parts.join(", ")
}

/** True when every cache hit in a slice had unavailable upstream pricing. */
export const isSavingsUnavailable = (savedUsd: number, hits: number, unpricedHits: number): boolean =>
  savedUsd === 0 && hits > 0 && unpricedHits >= hits

/** One usage bucket joined with the cache bucket that starts at the same instant. */
export interface JoinedBucket extends UsageFigures {
  bucketStart: string
  hits: number
  misses: number
  savedUsd: number
  unpricedHits: number
}

/**
 * Joins usage and cache buckets on their start instant, oldest first. Both
 * APIs bucket one window the same way, so a bucket only one side reports
 * still lines up. Invalid timestamps are skipped.
 */
export function joinBuckets(usage: readonly UsageTimeBucket[], cache: readonly CacheTimeBucket[]): JoinedBucket[] {
  const byStart = new Map<number, JoinedBucket>()
  const at = (iso: string): JoinedBucket | null => {
    const key = Date.parse(iso)
    if (Number.isNaN(key)) return null
    const bucket = byStart.get(key) ?? { bucketStart: iso, calls: 0, costUsd: 0, credits: 0, hits: 0, misses: 0, savedUsd: 0, unpricedHits: 0 }
    byStart.set(key, bucket)
    return bucket
  }
  for (const b of usage) {
    const bucket = at(b.bucketStart)
    if (bucket !== null) Object.assign(bucket, { calls: b.calls, costUsd: b.costUsd, credits: b.credits })
  }
  for (const b of cache) {
    const bucket = at(b.bucketStart)
    if (bucket !== null) Object.assign(bucket, { hits: b.hits, misses: b.misses, savedUsd: b.savingsUsd, unpricedHits: b.unpricedHits ?? 0 })
  }
  return [...byStart.entries()].sort(([a], [b]) => a - b).map(([, bucket]) => bucket)
}

/** One chart column: the metric paid upstream and what the cache served instead. */
export interface TimelinePoint {
  bucketStart: string
  paid: number
  /** Cache hits for calls, avoided dollars for cost; credits have no cache side. */
  cached: number
  hits?: number
  unpricedHits?: number
}

export const timelinePoints = (buckets: readonly JoinedBucket[], metric: UsageMetric): TimelinePoint[] =>
  buckets.map((b) => ({
    bucketStart: b.bucketStart, paid: metricValue(b, metric),
    cached: metric === "calls" ? b.hits : metric === "cost" ? b.savedUsd : 0,
    hits: b.hits, unpricedHits: b.unpricedHits,
  }))

/** Axis and table label of one bucket: the hour for the 24h window, else the day. */
export function bucketLabel(iso: string, hourly: boolean): string {
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  return hourly
    ? date.toLocaleString("en-US", { month: "short", day: "numeric", hour: "numeric", hour12: true })
    : date.toLocaleDateString("en-US", { month: "short", day: "numeric", timeZone: "UTC" })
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
  const shownCache = cacheState.status === "ready" ? cacheState.data : null
  const ordered = order === undefined ? [] : [...order.search.providers, ...order.fetch.providers].map((row) => row.provider)
  const used = usage?.byProvider.map((row) => row.provider) ?? []
  return {
    cache: shownCache,
    cacheState,
    buckets: usage === null ? [] : joinBuckets(usage.buckets, shownCache?.timeline ?? []),
    providerOptions: providerFilterOptions([...ordered, ...used], provider ?? ALL_PROVIDERS),
  }
}
