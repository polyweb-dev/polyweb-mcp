/**
 * Project usage reads: `GET /api/v1/projects/{id}/usage` and `/dashboard`.
 *
 * Both answer the same project-only shape. The payload is decoded from
 * `unknown`; decimal units arrive as strings or numbers and both are accepted.
 */
import { requestJson } from "@/shared/api/client"
import { normalizeUnitKind } from "@/shared/api/units"
import type { UsageWindow } from "@/shared/lib/usageWindow"
import type {
  PendingMeteringSummary, ProjectUsage, ProjectUsageEntry, ProjectUsageTotal, UsageFigures,
  UsageOperationRollup, UsageProviderRollup, UsageRollupMeta, UsageSummary, UsageTimeBucket,
} from "../model/types"

function asRecord(value: unknown): Record<string, unknown> | null {
  return typeof value === "object" && value !== null && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null
}

function asString(value: unknown): string | null {
  return typeof value === "string" && value !== "" ? value : null
}

/** A decimal string or a number; anything else, or a non-finite value, is 0. */
function asAmount(value: unknown): number {
  const parsed = typeof value === "number" ? value : typeof value === "string" ? Number(value) : NaN
  return Number.isFinite(parsed) ? parsed : 0
}

function asLatency(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) && value >= 0 ? value : null
}

/** A non-negative decimal string or number; anything else is null. */
function asCost(value: unknown): number | null {
  const parsed = typeof value === "number" ? value : typeof value === "string" && value.trim() !== "" ? Number(value) : NaN
  return Number.isFinite(parsed) && parsed >= 0 ? parsed : null
}

function asCount(value: unknown): number | null {
  return typeof value === "number" && Number.isInteger(value) && value >= 0 ? value : null
}

type TotalCost = Pick<ProjectUsageTotal, "costUsd" | "costEstimated" | "unpricedCount">

/**
 * Servers before priced usage send no cost fields: a USD row still reports
 * its dollars, and every event of another metered kind counts as unpriced.
 */
function decodeCost(record: Record<string, unknown>, total: Omit<ProjectUsageTotal, keyof TotalCost>): TotalCost {
  const reportsUsd = total.unitKind === "USD"
  const legacyUnpriced = reportsUsd || total.unitKind === "FREE" ? 0 : total.eventCount
  return {
    costUsd: asCost(record.cost_usd) ?? (reportsUsd ? total.totalUnits : null),
    costEstimated: record.cost_estimated === true,
    unpricedCount: asCount(record.unpriced_event_count) ?? legacyUnpriced,
  }
}

function decodeTotal(value: unknown): ProjectUsageTotal | null {
  const record = asRecord(value)
  const provider = asString(record?.provider)
  const operation = asString(record?.operation)
  if (record === null || provider === null || operation === null) return null
  const total = {
    provider,
    operation,
    totalUnits: asAmount(record.total_units),
    eventCount: Math.max(0, Math.round(asAmount(record.event_count))),
    unitKind: normalizeUnitKind(record.unit_kind),
  }
  return { ...total, ...decodeCost(record, total) }
}

function decodeEntry(value: unknown): ProjectUsageEntry | null {
  const record = asRecord(value)
  const provider = asString(record?.provider)
  const operation = asString(record?.operation)
  const observedAt = asString(record?.observed_at)
  if (record === null || provider === null || operation === null || observedAt === null) return null
  return {
    provider,
    operation,
    units: asAmount(record.units),
    observedAt,
    latencyMs: asLatency(record.latency_ms),
    status: record.status === "failure" ? "failure" : "success",
    unitKind: normalizeUnitKind(record.unit_kind),
    displayUnit: asString(record.display_unit),
  }
}

function decodeList<T>(value: unknown, decode: (item: unknown) => T | null): T[] {
  if (!Array.isArray(value)) return []
  return value.map(decode).filter((item): item is T => item !== null)
}

/** Figures of one rollup; `prefix` reads the summary's `total_*` fields. */
function decodeFigures(record: Record<string, unknown>, prefix = ""): UsageFigures {
  return {
    calls: asCount(record[`${prefix}calls`]) ?? 0,
    costUsd: asCost(record[`${prefix}cost_usd`]) ?? 0,
    credits: asCost(record[`${prefix}provider_credits`]) ?? 0,
  }
}

function decodePendingMetering(value: unknown): PendingMeteringSummary {
  const record = asRecord(value)
  if (record === null) return { count: 0, reservedCredits: 0, reservedCostUsd: 0 }
  return {
    count: asCount(record.count) ?? 0,
    reservedCredits: asCost(record.reserved_credits) ?? 0,
    reservedCostUsd: asCost(record.reserved_cost_usd) ?? 0,
  }
}

function decodeRollupMeta(record: Record<string, unknown>): UsageRollupMeta {
  return {
    costEstimated: record.cost_estimated === true,
    unpricedCalls: asCount(record.unpriced_calls) ?? 0,
    zeroCreditCalls: asCount(record.zero_credit_calls) ?? 0,
    unknownCreditCalls: asCount(record.unknown_credit_calls) ?? 0,
    retryCount: asCount(record.retry_count) ?? 0,
    pendingMetering: decodePendingMetering(record.pending_metering),
  }
}

function decodeSummary(value: unknown): UsageSummary {
  const record = asRecord(value) ?? {}
  return { ...decodeFigures(record, "total_"), ...decodeRollupMeta(record) }
}

function decodeProviderRollup(value: unknown): UsageProviderRollup | null {
  const record = asRecord(value)
  const provider = asString(record?.provider)
  return record === null || provider === null ? null : { provider, ...decodeFigures(record), ...decodeRollupMeta(record) }
}

function decodeOperationRollup(value: unknown): UsageOperationRollup | null {
  const record = asRecord(value)
  const operation = asString(record?.operation)
  return record === null || operation === null ? null : { operation, ...decodeFigures(record), ...decodeRollupMeta(record) }
}

function decodeBucket(value: unknown): UsageTimeBucket | null {
  const record = asRecord(value)
  const bucketStart = asString(record?.bucket_start)
  return record === null || bucketStart === null ? null : { bucketStart, ...decodeFigures(record) }
}

/** Decode one project usage payload; a body that is not an object is rejected. */
export function decodeProjectUsage(payload: unknown): ProjectUsage {
  const record = asRecord(payload)
  if (record === null) throw new Error("project usage response is not an object")
  return {
    projectId: asString(record.project_id) ?? "",
    totals: decodeList(record.totals, decodeTotal),
    recent: decodeList(record.recent_usage, decodeEntry),
    generatedAt: asString(record.generated_at) ?? "",
    summary: decodeSummary(record.summary),
    byProvider: decodeList(record.by_provider, decodeProviderRollup),
    byOperation: decodeList(record.by_operation, decodeOperationRollup),
    buckets: decodeList(record.daily_buckets, decodeBucket),
  }
}

async function readUsage(path: string, signal: AbortSignal | undefined): Promise<ProjectUsage> {
  const payload = await requestJson<unknown>(path, signal === undefined ? {} : { signal })
  return decodeProjectUsage(payload)
}

/** The time window and the optional provider a usage read covers. */
export interface UsageFilter {
  window?: UsageWindow
  provider?: string | null
}

/** Read the project's usage totals, rollups and recent ledger for one window and provider. */
export function getProjectUsage(projectId: string, filter: UsageFilter = {}, signal?: AbortSignal): Promise<ProjectUsage> {
  const params = new URLSearchParams()
  if (filter.window !== undefined) params.set("window", filter.window)
  if (filter.provider) params.set("provider", filter.provider)
  const path = `/api/v1/projects/${encodeURIComponent(projectId)}/usage`
  return readUsage(params.size > 0 ? `${path}?${params.toString()}` : path, signal)
}

/** Read the project's dashboard snapshot (its own usage only). */
export function getProjectDashboard(projectId: string, signal?: AbortSignal): Promise<ProjectUsage> {
  return readUsage(`/api/v1/projects/${encodeURIComponent(projectId)}/dashboard`, signal)
}
