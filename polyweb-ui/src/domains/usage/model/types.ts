/**
 * Project usage: the project's own usage ledger only. Shared provider quota
 * and health are installation-wide observations and never appear here.
 */
import type { UnitKind } from "@/shared/api/units"

/** Aggregated units of one provider and operation. */
export interface ProjectUsageTotal {
  /** Wire provider id; the feature resolves the display name. */
  provider: string
  operation: string
  totalUnits: number
  eventCount: number
  unitKind: UnitKind | null
  /** USD cost of the priced events (reported or estimated); null when no event has a known price. */
  costUsd: number | null
  /** At least one priced event was estimated from the catalog price, not reported by the provider. */
  costEstimated: boolean
  /** Events of the group with no known price. */
  unpricedCount: number
}

/** One privacy-projected recent usage event. */
export interface ProjectUsageEntry {
  provider: string
  operation: string
  units: number
  observedAt: string
  latencyMs: number | null
  status: "success" | "failure"
  unitKind: UnitKind | null
  displayUnit: string | null
}

/** Open settlement holds awaiting final vendor credit confirmation inside the window. */
export interface PendingMeteringSummary {
  count: number
  reservedCredits: number
  reservedCostUsd: number
}

/** Calls, USD cost and provider credits of one rollup; a server without rollups reports zeros. */
export interface UsageFigures {
  calls: number
  costUsd: number
  credits: number
}

/** Analytics metadata shared across window summary, provider rollups, and operation rollups. */
export interface UsageRollupMeta {
  costEstimated: boolean
  unpricedCalls: number
  zeroCreditCalls: number
  unknownCreditCalls: number
  retryCount: number
  pendingMetering: PendingMeteringSummary
}

/** Window totals; `costEstimated` marks a cost partly taken from catalog prices. */
export interface UsageSummary extends UsageFigures, UsageRollupMeta {}

export interface UsageProviderRollup extends UsageFigures, UsageRollupMeta {
  provider: string
}

export interface UsageOperationRollup extends UsageFigures, UsageRollupMeta {
  operation: string
}

/** One hourly (24h) or daily bucket; `bucketStart` matches the cache timeline buckets. */
export interface UsageTimeBucket extends UsageFigures {
  bucketStart: string
}

/** Usage snapshot of one project (`/usage` and `/dashboard` share the shape). */
export interface ProjectUsage {
  projectId: string
  totals: ProjectUsageTotal[]
  recent: ProjectUsageEntry[]
  generatedAt: string
  summary: UsageSummary
  byProvider: UsageProviderRollup[]
  byOperation: UsageOperationRollup[]
  buckets: UsageTimeBucket[]
}

/** Units of one unit kind; kinds are never summed together. */
export interface UsageUnitAmount {
  unitKind: UnitKind | null
  units: number
}
