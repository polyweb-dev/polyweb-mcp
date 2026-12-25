import { formatPercent } from "@/domains/cache"
import type { ProjectUsage } from "@/domains/usage"
import type { UsageWindow } from "@/shared/lib/usageWindow"
import { EstimatedMark } from "@/shared/ui/EstimatedMark"
import {
  formatMetric, headlineDetail, metricValue, rankByMetric, shareBarWidth, shareOf, timelinePoints, USAGE_METRIC_LABELS, USAGE_METRIC_TONES, type JoinedBucket, type UsageMetric,
} from "../model/usageDashboard"
import { usageProviderLabel } from "../model/usageView"
import { UsageProviderCell } from "./UsageProviderCell"
import { UsageTimelineChart } from "./UsageTimelineChart"

/**
 * The dashboard hero: the window's headline figure and its ranked providers
 * on the left, the hourly or daily timeline on the right. Without cache
 * figures (`withCache` false) the timeline leaves its cache side out.
 */
export function UsageHero({ usage, buckets, metric, window, provider, withCache }: {
  usage: ProjectUsage
  buckets: readonly JoinedBucket[]
  metric: UsageMetric
  window: UsageWindow
  provider: string | null
  withCache: boolean
}) {
  const total = metricValue(usage.summary, metric)
  const ranked = rankByMetric(usage.byProvider, (row) => metricValue(row, metric), (row) => usageProviderLabel(row.provider))
  const estimated = metric === "cost" && usage.summary.costEstimated
  const noun = USAGE_METRIC_LABELS[metric].toLowerCase()
  return (
    <div className="fs-panel grid grid-cols-1 gap-x-10 gap-y-8 p-5 lg:grid-cols-[minmax(0,2fr)_minmax(0,3fr)]">
      <div className="min-w-0 space-y-6">
        <div>
          <p className="text-[40px] font-semibold leading-none tracking-[-0.02em] text-[var(--text-strong)] tnum" title={estimated ? "Partly estimated from catalog prices" : undefined}>
            {estimated && <EstimatedMark />}{formatMetric(total, metric)}
          </p>
          <p className="mt-2 text-[12px] text-[var(--muted)] tnum">{headlineDetail(usage.summary, usage.byProvider.length, metric)}</p>
        </div>
        {ranked.length === 0 ? <p className="text-[13px] text-[var(--muted)]">No provider calls in this window</p> : (
          <ol aria-label="Usage by provider" className="space-y-3.5">
            {ranked.map((row) => {
              const value = metricValue(row, metric)
              const share = shareOf(value, total)
              return (
                <li key={row.provider} className="space-y-1.5">
                  <div className="flex items-baseline justify-between gap-3 text-[13px]">
                    <span className="flex min-w-0 items-baseline gap-2">
                      <UsageProviderCell provider={row.provider} />
                      {metric !== "calls" && (
                        <span className="truncate text-[12px] text-[var(--muted)] tnum">{row.calls.toLocaleString("en-US")} {row.calls === 1 ? "call" : "calls"}</span>
                      )}
                    </span>
                    <span className="shrink-0 font-medium text-[var(--text-strong)] tnum">
                      {metric === "credits" && value === 0 && row.unknownCreditCalls > 0
                        ? "Unknown"
                        : formatMetric(value, metric)}
                    </span>
                  </div>
                  <div className="flex items-center gap-2.5">
                    <div aria-hidden="true" className="h-1 min-w-0 flex-1 rounded-full bg-[var(--raised)]">
                      <span className="block h-full rounded-full" style={{ width: shareBarWidth(share), background: USAGE_METRIC_TONES[metric] }} />
                    </div>
                    <span className="w-24 shrink-0 text-right text-[11px] text-[var(--muted)] tnum">{formatPercent(share)} of {noun}</span>
                  </div>
                </li>
              )
            })}
          </ol>
        )}
      </div>
      {/* A new project, window, metric or provider filter drops any pinned column. */}
      <UsageTimelineChart
        key={`${usage.projectId}:${window}:${metric}:${provider ?? ""}`}
        points={timelinePoints(buckets, metric)} metric={metric} hourly={window === "24h"} withCache={withCache}
      />
    </div>
  )
}
