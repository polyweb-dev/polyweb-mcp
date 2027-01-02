import { formatPercent } from "@/domains/cache"
import { formatCallCost } from "@/domains/providers"
import type { UsageFigures } from "@/domains/usage"
import { formatCacheSavingsUsd } from "@/shared/lib/cacheProvenance"
import { EstimatedMark } from "@/shared/ui/EstimatedMark"
import { formatMetric, isSavingsUnavailable, metricValue, shareOf, USAGE_METRIC_TONES, type UsageMetric } from "../model/usageDashboard"
import { renderShareCell, renderUsageTable, type UsageColumn } from "./usageTableParts"

/** One breakdown row; cache figures are set only where the cache reports them (per day). */
export interface UsageRollupRow extends UsageFigures {
  key: string
  label: string
  free?: boolean
  costEstimated?: boolean
  creditsRecorded?: boolean
  zeroCreditCalls?: number
  unknownCreditCalls?: number
  retryCount?: number
  cache?: { hits: number; misses: number; savedUsd: number; unpricedHits?: number }
}

const NUM = "tnum text-right"
const NO_CACHE = { hits: 0, misses: 0, savedUsd: 0, unpricedHits: 0 }
const dash = (text: string, zero: boolean) => (zero ? <span className="text-[var(--muted)]">—</span> : text)

function renderSavingsCell(cache: NonNullable<UsageRollupRow["cache"]>) {
  const unpriced = cache.unpricedHits ?? 0
  if (isSavingsUnavailable(cache.savedUsd, cache.hits, unpriced)) {
    return <td className={NUM} title={`Pricing unavailable for ${cache.hits} cache ${cache.hits === 1 ? "hit" : "hits"}`}><span className="text-[var(--muted)]">—</span></td>
  }
  const note = unpriced > 0 ? ` (${unpriced} unpriced ${unpriced === 1 ? "hit" : "hits"} excluded)` : ""
  if (cache.savedUsd > 0) return <td className={`${NUM} text-[var(--accent-seafoam)]`} title={`Estimated upstream spend avoided, not an actual invoice reduction${note}`}><EstimatedMark />{formatCacheSavingsUsd(cache.savedUsd)}</td>
  if (cache.hits > 0) return <td className={NUM} title={`No estimated spend avoided ($0.00)${note}`}>{formatCacheSavingsUsd(0)}</td>
  return <td className={NUM}><span className="text-[var(--muted)]">—</span></td>
}

function renderCostCell(row: UsageRollupRow) {
  if (row.costUsd > 0) {
    return (
      <td className={NUM} title={row.costEstimated ? "Estimated from the catalog price" : undefined}>
        {row.costEstimated && <EstimatedMark />}
        {formatMetric(row.costUsd, "cost")}
      </td>
    )
  }
  if (row.free) return <td className={NUM}>{formatCallCost(0)}</td>
  if ((row.zeroCreditCalls ?? 0) > 0 && (row.unknownCreditCalls ?? 0) === 0) {
    return <td className={NUM}>$0.00</td>
  }
  return <td className={NUM}><span className="text-[var(--muted)]">—</span></td>
}

function renderCreditsCell(row: UsageRollupRow) {
  const unknown = row.unknownCreditCalls ?? 0
  if (unknown > 0 && row.credits === 0) {
    return <td className={NUM} title="Credit charge unknown or pending metering"><span className="text-[var(--muted)]">Unknown</span></td>
  }
  if (unknown > 0 && row.credits > 0) {
    return (
      <td className={NUM} title={`${unknown} call(s) with unknown or pending credit charge`}>
        {formatMetric(row.credits, "credits")} <span className="text-[11px] text-[var(--muted)]">(+{unknown}?)</span>
      </td>
    )
  }
  const hasZero = row.creditsRecorded || (row.zeroCreditCalls ?? 0) > 0
  return <td className={NUM}>{dash(formatMetric(row.credits, "credits"), row.credits === 0 && !hasZero)}</td>
}

function rowShowsCredits(row: UsageRollupRow): boolean {
  return (
    row.credits > 0 ||
    Boolean(row.creditsRecorded) ||
    (row.zeroCreditCalls ?? 0) > 0 ||
    (row.unknownCreditCalls ?? 0) > 0
  )
}

interface RollupTableFlags {
  withCache: boolean
  withCredits: boolean
  withRetries: boolean
}

function buildRollupColumns(heading: string, flags: RollupTableFlags): UsageColumn[] {
  const cols: UsageColumn[] = [{ label: heading }, { label: "Share" }, { label: "Calls", numeric: true }]
  if (flags.withCache) cols.push({ label: "Cache hits", numeric: true })
  cols.push({ label: "Cost", numeric: true })
  if (flags.withCache) {
    cols.push({ label: "Est. avoided", numeric: true, hint: "Estimated upstream spend avoided by cache hits, not an actual invoice reduction" })
  }
  if (flags.withCredits) cols.push({ label: "Provider credits", numeric: true })
  if (flags.withRetries) cols.push({ label: "Retries", numeric: true })
  return cols
}

function renderCacheHitsCell(cache: { hits: number; misses: number }) {
  const lookups = cache.hits + cache.misses
  return (
    <td className={NUM}>
      {cache.hits.toLocaleString("en-US")}
      {lookups > 0 && <span className="ml-1.5 text-[12px] text-[var(--muted)]">{formatPercent(cache.hits / lookups, 0)}</span>}
    </td>
  )
}

function renderRollupRow(row: UsageRollupRow, metric: UsageMetric, total: number, flags: RollupTableFlags) {
  const cache = row.cache ?? NO_CACHE
  const retries = row.retryCount ?? 0
  return (
    <tr key={row.key}>
      <td className="whitespace-nowrap font-medium text-[var(--text-strong)]">{row.label}</td>
      {renderShareCell(shareOf(metricValue(row, metric), total), USAGE_METRIC_TONES[metric])}
      <td className={NUM}>{row.calls.toLocaleString("en-US")}</td>
      {flags.withCache && renderCacheHitsCell(cache)}
      {renderCostCell(row)}
      {flags.withCache && renderSavingsCell(cache)}
      {flags.withCredits && renderCreditsCell(row)}
      {flags.withRetries && <td className={NUM}>{dash(retries.toLocaleString("en-US"), retries === 0)}</td>}
    </tr>
  )
}

/** Operation or day rollups with an inline share bar of the active metric; per-day rows add cache columns. */
export function UsageRollupTable({ heading, rows, metric }: { heading: string; rows: readonly UsageRollupRow[]; metric: UsageMetric }) {
  const flags: RollupTableFlags = {
    withCache: rows.some((row) => row.cache !== undefined),
    withCredits: rows.some(rowShowsCredits),
    withRetries: rows.some((row) => (row.retryCount ?? 0) > 0),
  }
  const total = rows.reduce((sum, row) => sum + metricValue(row, metric), 0)
  return renderUsageTable({
    label: "Usage breakdown",
    columns: buildRollupColumns(heading, flags),
    rows: rows.map((row) => renderRollupRow(row, metric, total, flags)),
  })
}
