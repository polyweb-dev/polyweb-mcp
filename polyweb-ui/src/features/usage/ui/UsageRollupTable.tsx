import { formatPercent } from "@/domains/cache"
import { formatCallCost } from "@/domains/providers"
import type { UsageFigures } from "@/domains/usage"
import { formatCacheSavingsUsd } from "@/shared/lib/cacheProvenance"
import { EstimatedMark } from "@/shared/ui/EstimatedMark"
import { formatMetric, metricValue, shareOf, USAGE_METRIC_TONES, type UsageMetric } from "../model/usageDashboard"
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
  cache?: { hits: number; misses: number; savedUsd: number }
}

const NUM = "tnum text-right"
const NO_CACHE = { hits: 0, misses: 0, savedUsd: 0 }
const dash = (text: string, zero: boolean) => (zero ? <span className="text-[var(--muted)]">—</span> : text)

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

/** Operation or day rollups with an inline share bar of the active metric; per-day rows add cache columns. */
export function UsageRollupTable({ heading, rows, metric }: { heading: string; rows: readonly UsageRollupRow[]; metric: UsageMetric }) {
  const withCache = rows.some((row) => row.cache !== undefined)
  const withCredits = rows.some(
    (row) => row.credits > 0 || row.creditsRecorded || (row.zeroCreditCalls ?? 0) > 0 || (row.unknownCreditCalls ?? 0) > 0,
  )
  const withRetries = rows.some((row) => (row.retryCount ?? 0) > 0)
  const total = rows.reduce((sum, row) => sum + metricValue(row, metric), 0)
  const columns: UsageColumn[] = [
    { label: heading }, { label: "Share" }, { label: "Calls", numeric: true },
    ...(withCache ? [{ label: "Cache hits", numeric: true }] : []),
    { label: "Cost", numeric: true },
    ...(withCache ? [{ label: "Avoided", numeric: true, hint: "Spend the cache avoided, estimated from catalog prices" }] : []),
    ...(withCredits ? [{ label: "Provider credits", numeric: true }] : []),
    ...(withRetries ? [{ label: "Retries", numeric: true }] : []),
  ]
  return renderUsageTable({
    label: "Usage breakdown",
    columns,
    rows: rows.map((row) => {
      const cache = row.cache ?? NO_CACHE
      const lookups = cache.hits + cache.misses
      return (
        <tr key={row.key}>
          <td className="whitespace-nowrap font-medium text-[var(--text-strong)]">{row.label}</td>
          {renderShareCell(shareOf(metricValue(row, metric), total), USAGE_METRIC_TONES[metric])}
          <td className={NUM}>{row.calls.toLocaleString("en-US")}</td>
          {withCache && (
            <td className={NUM}>
              {cache.hits.toLocaleString("en-US")}
              {lookups > 0 && <span className="ml-1.5 text-[12px] text-[var(--muted)]">{formatPercent(cache.hits / lookups, 0)}</span>}
            </td>
          )}
          {renderCostCell(row)}
          {withCache && <td className={`${NUM} text-[var(--accent-seafoam)]`}>{dash(formatCacheSavingsUsd(cache.savedUsd), cache.savedUsd === 0)}</td>}
          {withCredits && renderCreditsCell(row)}
          {withRetries && <td className={NUM}>{dash((row.retryCount ?? 0).toLocaleString("en-US"), (row.retryCount ?? 0) === 0)}</td>}
        </tr>
      )
    }),
  })
}
