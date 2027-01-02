import { formatPercent } from "@/domains/cache"
import type { UsageSummary } from "@/domains/usage"
import { formatCacheSavingsUsd } from "@/shared/lib/cacheProvenance"
import { formatLatency } from "@/shared/lib/formatTime"
import { EstimatedMark } from "@/shared/ui/EstimatedMark"
import { Section } from "@/shared/ui/Section"
import { Stat, type StatProps } from "@/shared/ui/Stat"
import { formatMetric, isSavingsUnavailable, type UsageCacheState } from "../model/usageDashboard"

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

function speedDetail(d: Extract<UsageCacheState, { status: "ready" }>["data"], hit: string): string {
  const upstreamLat = d.avgUpstreamHitLatencyMs ?? 0
  if ((d.upstreamHits ?? 0) > 0 && upstreamLat > 0) {
    return `${hitLatency(d.avgLocalHitLatencyMs ?? d.avgHitLatencyMs)} local · ${hitLatency(upstreamLat)} upstream`
  }
  return d.avgMissLatencyMs > 0 ? `${hit} hit vs ${formatLatency(d.avgMissLatencyMs)} live` : `${hit} average hit`
}

function speedStat(state: UsageCacheState): StatProps {
  if (state.status !== "ready") return pendingCacheStat("Cache speed", state)
  const d = state.data
  if (d.totalHits === 0) return { label: "Cache speed", value: "—", detail: "Waiting for cache hits" }
  const hit = hitLatency(d.avgHitLatencyMs)
  const value = d.speedupFactor !== null && d.speedupFactor >= 1 ? `${d.speedupFactor.toFixed(1)}x faster` : hit
  return { label: "Cache speed", value, detail: speedDetail(d, hit) }
}

function hitStat(state: UsageCacheState): StatProps {
  if (state.status !== "ready") return pendingCacheStat("Cache hits", state)
  const d = state.data
  const upstreamHits = d.upstreamHits ?? 0
  const localHits = d.localHits ?? Math.max(0, d.totalHits - upstreamHits)
  const detail =
    d.totalLookups === 0
      ? "No lookups in this window"
      : upstreamHits > 0
        ? `${formatPercent(d.hitRate)} · ${num(localHits)} local, ${num(upstreamHits)} upstream`
        : `${formatPercent(d.hitRate)} hit rate`
  return {
    label: "Cache hits",
    value: num(d.totalHits),
    detail,
  }
}

function savingsOrigins(local: number | undefined, upstream: number | undefined, saved: number): string {
  const upstreamSaved = upstream ?? 0
  const localSaved = local ?? Math.max(0, saved - upstreamSaved)
  return upstreamSaved > 0 ? ` · ${formatCacheSavingsUsd(localSaved)} local · ${formatCacheSavingsUsd(upstreamSaved)} upstream` : ""
}

function savingsStat(state: UsageCacheState): StatProps {
  if (state.status !== "ready") return pendingCacheStat("Estimated cache savings", state)
  const d = state.data
  const saved = d.estimatedSavingsUsd
  const unpriced = d.unpricedHits ?? 0
  const callsText = `${num(d.quotaCallsAvoided)} upstream ${d.quotaCallsAvoided === 1 ? "call" : "calls"} avoided`
  if (isSavingsUnavailable(saved, d.totalHits, unpriced)) {
    return { label: "Estimated cache savings", value: <span className="text-[var(--muted)]">—</span>, detail: `Pricing unavailable · ${callsText}` }
  }
  const origins = savingsOrigins(d.localSavingsUsd, d.upstreamSavingsUsd, saved)
  const detail = `${callsText}${origins}${unpriced > 0 ? ` · ${num(unpriced)} unpriced` : ""} · estimate, not invoice reduction`
  const val = (
    <span className={saved > 0 ? "text-[var(--accent-seafoam)]" : undefined} title="Estimated upstream spend avoided from provider rates; not an actual invoice reduction">
      {saved > 0 && <EstimatedMark />}<span>{formatCacheSavingsUsd(saved)}</span>
    </span>
  )
  return { label: "Estimated cache savings", value: val, detail }
}

function liveStat(summary: UsageSummary): StatProps {
  let detail: StatProps["detail"]
  if (summary.calls > 0 && summary.costUsd === 0 && summary.unpricedCalls > 0) {
    detail = summary.credits > 0
      ? `${formatMetric(summary.credits, "credits")} provider ${summary.credits === 1 ? "credit" : "credits"}`
      : summary.unknownCreditCalls > 0
        ? "Credits unknown / pending"
        : "Cost not reported"
  } else {
    const amount = formatMetric(summary.costUsd, "cost")
    detail = summary.costEstimated && summary.costUsd > 0 ? <><EstimatedMark />{amount} spent</> : `${amount} spent`
  }
  return { label: "Live upstream calls", value: num(summary.calls), detail }
}

function pendingHoldItem(pending: UsageSummary["pendingMetering"]) {
  if (pending.count === 0) return null
  const noun = pending.count === 1 ? "hold" : "holds"
  return (
    <span className="text-[var(--status-warning)]">
      Pending metering: <strong className="font-medium">{num(pending.count)} {noun}</strong>
      {pending.reservedCredits > 0 && (
        <> ({formatMetric(pending.reservedCredits, "credits")} cr reserved, ~{formatMetric(pending.reservedCostUsd, "cost")})</>
      )}
    </span>
  )
}

function meteringNotice(summary: UsageSummary) {
  const { retryCount, pendingMetering, zeroCreditCalls, unknownCreditCalls } = summary
  if (retryCount + pendingMetering.count + zeroCreditCalls + unknownCreditCalls === 0) return null
  return (
    <div
      data-testid="usage-metering-strip"
      className="mt-3 flex flex-wrap items-center gap-x-6 gap-y-1.5 rounded-lg border border-[var(--border-subtle)] bg-[var(--elevated)] px-3.5 py-2 text-[12px] tnum"
    >
      {retryCount > 0 && <span className="text-[var(--muted)]">Retries: <strong className="font-medium text-[var(--text-strong)]">{num(retryCount)}</strong></span>}
      {pendingHoldItem(pendingMetering)}
      {zeroCreditCalls > 0 && <span className="text-[var(--muted)]">Confirmed 0-credit calls: <strong className="font-medium text-[var(--text-strong)]">{num(zeroCreditCalls)}</strong></span>}
      {unknownCreditCalls > 0 && <span className="text-[var(--muted)]">Unknown credit calls: <strong className="font-medium text-[var(--status-warning)]">{num(unknownCreditCalls)}</strong></span>}
    </div>
  )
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
      {meteringNotice(summary)}
    </Section>
  )
}
