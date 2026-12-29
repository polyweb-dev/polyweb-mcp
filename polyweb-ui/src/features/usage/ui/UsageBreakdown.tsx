import { useState } from "react"
import type { ProjectOrder } from "@/domains/routing"
import { usageOperationLabel, usageTotalsView, type ProjectUsage } from "@/domains/usage"
import { Section } from "@/shared/ui/Section"
import { SegmentedControl } from "@/shared/ui/SegmentedControl"
import { bucketLabel, metricValue, rankByMetric, type JoinedBucket, type UsageMetric } from "../model/usageDashboard"
import { UsageRollupTable, type UsageRollupRow } from "./UsageRollupTable"
import { UsageTotalsTable } from "./UsageTotalsTable"

type BreakdownView = "Provider" | "Operation" | "Day"

/** Busy buckets newest first; a day only the cache served still lists its hits. */
function dayRows(buckets: readonly JoinedBucket[], withCache: boolean, hourly: boolean): UsageRollupRow[] {
  return buckets.filter((b) => b.calls + b.hits > 0).reverse().map((b) => ({
    key: b.bucketStart, label: bucketLabel(b.bucketStart, hourly), calls: b.calls, costUsd: b.costUsd, credits: b.credits,
    ...(withCache ? { cache: { hits: b.hits, misses: b.misses, savedUsd: b.savedUsd, unpricedHits: b.unpricedHits } } : {}),
  }))
}

/** Operation rollups carrying the same free, estimated, and credit-unit metadata as the Provider view. */
function operationRows(usage: ProjectUsage, order: ProjectOrder | undefined, metric: UsageMetric): UsageRollupRow[] {
  const byOp = new Map<string, { free: boolean; unreported: boolean; estimated: boolean; creditsRecorded: boolean }>()
  for (const row of usageTotalsView(usage.totals, order).rows) {
    const cur = byOp.get(row.operation) ?? { free: false, unreported: false, estimated: false, creditsRecorded: false }
    cur.free = cur.free || row.free
    cur.unreported = cur.unreported || row.unreportedCost
    cur.estimated = cur.estimated || row.estimated
    cur.creditsRecorded = cur.creditsRecorded || row.credits !== null
    byOp.set(row.operation, cur)
  }
  return rankByMetric(
    usage.byOperation.map((row) => {
      const meta = byOp.get(row.operation)
      return {
        ...row,
        key: row.operation,
        label: usageOperationLabel(row.operation),
        free: meta !== undefined && meta.free && !meta.unreported,
        costEstimated: row.costEstimated || (meta?.estimated ?? false),
        creditsRecorded: (meta?.creditsRecorded ?? false) || row.zeroCreditCalls > 0,
        zeroCreditCalls: row.zeroCreditCalls,
        unknownCreditCalls: row.unknownCreditCalls,
        retryCount: row.retryCount,
      }
    }),
    (row) => metricValue(row, metric), (row) => row.label,
  )
}

/** The window broken down by provider and operation, by operation, or by day/hour, ranked by the active metric. */
export function UsageBreakdown({ usage, buckets, withCache, order, metric, hourly }: {
  usage: ProjectUsage
  buckets: readonly JoinedBucket[]
  withCache: boolean
  order?: ProjectOrder
  metric: UsageMetric
  hourly: boolean
}) {
  const [view, setView] = useState<BreakdownView>("Provider")
  const bucketHeading = hourly ? "Hour" : "Day"
  const options = ["Provider", "Operation", bucketHeading] as const
  const operations = operationRows(usage, order, metric)
  return (
    <Section
      title="Breakdown"
      actions={
        <SegmentedControl
          ariaLabel="Breakdown view" options={options} value={view === "Day" ? bucketHeading : view}
          onChange={(next) => setView(next === "Operation" ? "Operation" : next === bucketHeading ? "Day" : "Provider")}
        />
      }
    >
      {view === "Provider" && <UsageTotalsTable totals={usage.totals} order={order} metric={metric} />}
      {view === "Operation" && <UsageRollupTable heading="Operation" rows={operations} metric={metric} />}
      {view === "Day" && <UsageRollupTable heading={bucketHeading} rows={dayRows(buckets, withCache, hourly)} metric={metric} />}
    </Section>
  )
}
