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
  if (cache.savedUsd > 0) {
    const note = unpriced > 0 ? ` (${unpriced} unpriced ${unpriced === 1 ? "hit" : "hits"} excluded)` : ""
    return <td className={`${NUM} text-[var(--accent-seafoam)]`} title={`Estimated upstream spend avoided, not an actual invoice reduction${note}`}><EstimatedMark />{formatCacheSavingsUsd(cache.savedUsd)}</td>
  }
  if (cache.hits > 0) return <td className={NUM} title="Genuinely free cache hits ($0.00 avoided)">{formatCacheSavingsUsd(0)}</td>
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
  return <td className={NUM}><span className="text-[var(--muted)]">—</span></td>
}

/** Operation or day rollups with an inline share bar of the active metric; per-day rows add cache columns. */
export function UsageRollupTable({ heading, rows, metric }: { heading: string; rows: readonly UsageRollupRow[]; metric: UsageMetric }) {
  const withCache = rows.some((row) => row.cache !== undefined)
  const withCredits = rows.some((row) => row.credits > 0)
  const total = rows.reduce((sum, row) => sum + metricValue(row, metric), 0)
  const columns: UsageColumn[] = [
    { label: heading }, { label: "Share" }, { label: "Calls", numeric: true },
    ...(withCache ? [{ label: "Cache hits", numeric: true }] : []),
    { label: "Cost", numeric: true },
    ...(withCache ? [{ label: "Est. avoided", numeric: true, hint: "Estimated upstream spend avoided by cache hits, not an actual invoice reduction" }] : []),
    ...(withCredits ? [{ label: "Provider credits", numeric: true }] : []),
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
          {withCache && renderSavingsCell(cache)}
          {withCredits && <td className={NUM}>{dash(formatMetric(row.credits, "credits"), row.credits === 0 && !row.creditsRecorded)}</td>}
        </tr>
      )
    }),
  })
}
