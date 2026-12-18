import { formatPercent, type CacheMetricsSnapshot } from "@/domains/cache"
import type { UsageSummary } from "@/domains/usage"
import { formatCacheSavingsUsd } from "@/shared/lib/cacheProvenance"
import { formatLatency } from "@/shared/lib/formatTime"
import { Section } from "@/shared/ui/Section"
import { Stat, type StatProps } from "@/shared/ui/Stat"
import { formatMetric } from "../model/usageDashboard"

const num = (n: number): string => n.toLocaleString("en-US")
const NO_CACHE = "No cache figures for this view"

function speedStat(d: CacheMetricsSnapshot | null): StatProps {
  if (d === null || d.totalHits === 0) return { label: "Cache speed", value: "—", detail: d === null ? NO_CACHE : "Waiting for cache hits" }
  const value = d.speedupFactor !== null && d.speedupFactor >= 1 ? `${d.speedupFactor.toFixed(1)}x faster` : formatLatency(d.avgHitLatencyMs)
  const detail = d.avgMissLatencyMs > 0 ? `${formatLatency(d.avgHitLatencyMs)} hit vs ${formatLatency(d.avgMissLatencyMs)} live` : `${formatLatency(d.avgHitLatencyMs)} average hit`
  return { label: "Cache speed", value, detail }
}

function hitStat(d: CacheMetricsSnapshot | null): StatProps {
  if (d === null) return { label: "Cache hits", value: "—", detail: NO_CACHE }
  return { label: "Cache hits", value: num(d.totalHits), detail: d.totalLookups > 0 ? `${formatPercent(d.hitRate)} hit rate` : "No lookups in this window" }
}

function savingsStat(d: CacheMetricsSnapshot | null): StatProps {
  if (d === null) return { label: "Estimated cache savings", value: "—", detail: NO_CACHE }
  const saved = d.estimatedSavingsUsd
  const avoided = d.quotaCallsAvoided
  return {
    label: "Estimated cache savings",
    value: <span className={saved > 0 ? "text-[var(--accent-seafoam)]" : undefined}>{formatCacheSavingsUsd(saved)}</span>,
    detail: `${num(avoided)} upstream ${avoided === 1 ? "call" : "calls"} avoided`,
  }
}

/** One row of window totals: every call the project served, split into cache hits and live upstream calls. */
export function UsageKpiStrip({ summary, cache }: { summary: UsageSummary; cache: CacheMetricsSnapshot | null }) {
  const hits = cache?.totalHits ?? 0
  const stats: StatProps[] = [
    { label: "Processed calls", value: num(summary.calls + hits), detail: cache === null ? "Live calls only" : `${num(hits)} cached, ${num(summary.calls)} live` },
    hitStat(cache),
    { label: "Live upstream calls", value: num(summary.calls), detail: `${formatMetric(summary.costUsd, "cost")} spent` },
    savingsStat(cache),
    speedStat(cache),
  ]
  return (
    <Section title="Totals">
      <dl className="grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-5">
        {stats.map((stat) => <Stat key={stat.label} {...stat} />)}
      </dl>
    </Section>
  )
}
