import { formatPercent } from "@/domains/cache"
import type { UsageSummary } from "@/domains/usage"
import { formatCacheSavingsUsd } from "@/shared/lib/cacheProvenance"
import { formatLatency } from "@/shared/lib/formatTime"
import { EstimatedMark } from "@/shared/ui/EstimatedMark"
import { Section } from "@/shared/ui/Section"
import { Stat, type StatProps } from "@/shared/ui/Stat"
import { formatMetric, type UsageCacheState } from "../model/usageDashboard"

const num = (n: number): string => n.toLocaleString("en-US")
const hitLatency = (ms: number): string => (ms > 0 && ms < 1 ? "<1 ms" : formatLatency(ms))
const NO_CACHE = "No cache figures for this view"
const LOADING_CACHE = "Loading cache figures…"

function pendingCacheStat(label: string, state: Extract<UsageCacheState, { status: "loading" | "omitted" }>): StatProps {
  return { label, value: "—", detail: state.status === "loading" ? LOADING_CACHE : NO_CACHE }
}

function processedStat(summary: UsageSummary, state: UsageCacheState): StatProps {
  if (state.status === "loading") return { label: "Processed calls", value: "—", detail: LOADING_CACHE }
  if (state.status === "omitted") return { label: "Processed calls", value: num(summary.calls), detail: "Live calls only" }
  const hits = state.data.totalHits
  return { label: "Processed calls", value: num(summary.calls + hits), detail: `${num(hits)} cached, ${num(summary.calls)} live` }
}

function speedStat(state: UsageCacheState): StatProps {
  if (state.status !== "ready") return pendingCacheStat("Cache speed", state)
  const d = state.data
  if (d.totalHits === 0) return { label: "Cache speed", value: "—", detail: "Waiting for cache hits" }
  const hit = hitLatency(d.avgHitLatencyMs)
  const value = d.speedupFactor !== null && d.speedupFactor >= 1 ? `${d.speedupFactor.toFixed(1)}x faster` : hit
  const detail = d.avgMissLatencyMs > 0 ? `${hit} hit vs ${formatLatency(d.avgMissLatencyMs)} live` : `${hit} average hit`
  return { label: "Cache speed", value, detail }
}

function hitStat(state: UsageCacheState): StatProps {
  if (state.status !== "ready") return pendingCacheStat("Cache hits", state)
  const d = state.data
  return { label: "Cache hits", value: num(d.totalHits), detail: d.totalLookups > 0 ? `${formatPercent(d.hitRate)} hit rate` : "No lookups in this window" }
}

function savingsStat(state: UsageCacheState): StatProps {
  if (state.status !== "ready") return pendingCacheStat("Estimated cache savings", state)
  const { estimatedSavingsUsd: saved, quotaCallsAvoided: avoided, totalHits } = state.data
  const unpriced = state.data.unpricedHits ?? 0
  const callsText = `${num(avoided)} upstream ${avoided === 1 ? "call" : "calls"} avoided`
  if (saved === 0 && totalHits > 0 && unpriced >= totalHits) {
    return {
      label: "Estimated cache savings",
      value: <span className="text-[var(--muted)]">—</span>,
      detail: `Pricing unavailable · ${callsText}`,
    }
  }
  const detail = unpriced > 0
    ? `${callsText} · ${num(unpriced)} unpriced · estimate, not invoice reduction`
    : `${callsText} · estimate, not invoice reduction`
  return {
    label: "Estimated cache savings",
    value: (
      <span
        className={saved > 0 ? "text-[var(--accent-seafoam)]" : undefined}
        title="Estimated upstream spend avoided from provider rates; not an actual invoice reduction"
      >
        {saved > 0 && <EstimatedMark />}
        <span>{formatCacheSavingsUsd(saved)}</span>
      </span>
    ),
    detail,
  }
}

function liveStat(summary: UsageSummary): StatProps {
  let detail: StatProps["detail"]
  if (summary.calls > 0 && summary.costUsd === 0 && summary.unpricedCalls > 0) {
    detail = summary.credits > 0
      ? `${formatMetric(summary.credits, "credits")} provider ${summary.credits === 1 ? "credit" : "credits"}`
      : "Cost not reported"
  } else {
    const amount = formatMetric(summary.costUsd, "cost")
    detail = summary.costEstimated && summary.costUsd > 0 ? <><EstimatedMark />{amount} spent</> : `${amount} spent`
  }
  return { label: "Live upstream calls", value: num(summary.calls), detail }
}

/** One row of window totals: every call the project served, split into cache hits and live upstream calls. */
export function UsageKpiStrip({ summary, cacheState }: { summary: UsageSummary; cacheState: UsageCacheState }) {
  const stats: StatProps[] = [
    processedStat(summary, cacheState),
    hitStat(cacheState),
    liveStat(summary),
    savingsStat(cacheState),
    speedStat(cacheState),
  ]
  return (
    <Section title="Totals">
      <dl className="grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-5">
        {stats.map((stat) => <Stat key={stat.label} {...stat} />)}
      </dl>
    </Section>
  )
}
