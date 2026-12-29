import type { ReactNode } from "react"
import { cn } from "cn"
import type { TraceDetail, TraceProviderAttempt } from "@/domains/activity"
import { providerIdentity } from "@/domains/providers"
import { formatCacheAge, formatCacheDuration, formatCacheModeLabel, formatCacheOriginLabel, formatCacheSavingsUsd, formatPolicyBypassReason, formatSimilarityPercent, formatVolatilityLabel, isCacheHitTier } from "@/shared/lib/cacheProvenance"
import { formatLatency } from "@/shared/lib/formatTime"
import { CacheTierBadge } from "@/shared/ui/CacheTierBadge"
import { EstimatedMark } from "@/shared/ui/EstimatedMark"
import { ProviderBadge } from "@/shared/ui/ProviderBadge"
import { TraceActorCell } from "@/domains/activity"
import { formatTraceBilling, formatTraceRouting } from "../model/traceRowPresentation"
import { TraceStatusPill } from "./TraceStatusPill"

const AGGREGATED_PROVIDER = "aggregated"

type Fact = readonly [label: string, value: ReactNode, title?: string]

/** How a strip of up to five facts fills the rail's five shared columns. */
const COLUMN_SPANS: Record<number, readonly string[]> = {
  1: ["lg:col-span-5"],
  2: ["lg:col-span-3", "lg:col-span-2"],
  3: ["", "lg:col-span-2", "lg:col-span-2"],
  4: ["", "lg:col-span-2", "", ""],
}

/**
 * One strip of the rail. Up to five facts share five columns, so dividers line
 * up between strips; more facts split a single row evenly. Below `lg` the cells
 * wrap and grow, so a row is always full.
 *
 * Every cell draws its own top and left hairline and the rail clips the ones on
 * its outer edge. No border depends on a cell's position, so none can go
 * missing when the number of facts or columns changes.
 */
function factStrip(facts: readonly Fact[], ariaLabel?: string): ReactNode {
  if (facts.length === 0) return null
  const columns = facts.length > 5 ? "lg:auto-cols-fr lg:grid-flow-col" : "lg:grid-cols-5"
  return (
    <dl aria-label={ariaLabel} className={cn("-ml-px flex flex-wrap first:-mt-px lg:grid", columns)}>
      {facts.map(([label, value, title], index) => (
        <div
          key={label}
          className={cn(
            "min-w-0 flex-[1_1_8rem] border-t border-l border-[var(--hairline)] px-3 py-1.5",
            COLUMN_SPANS[facts.length]?.[index]
          )}
        >
          <dt className="text-[10px] leading-4 text-[var(--muted)]">{label}</dt>
          <dd title={title} className="min-w-0 text-[12px] leading-4 text-[var(--text-strong)] tnum [overflow-wrap:anywhere]">{value}</dd>
        </div>
      ))}
    </dl>
  )
}

/**
 * The recorded provider identity: a logo and name for a known provider, the
 * plain group label for a fanout, and the recorded text when nothing was named.
 */
function providerCell(trace: TraceDetail, attempt: TraceProviderAttempt | null, isCached: boolean): ReactNode {
  const providerId = attempt !== null ? attempt.providerId : (isCached && trace.cacheSourceProvider) || trace.provider
  const label = attempt === null ? trace.providerLabel : attempt.providerLabel
  if (providerId === null || providerId === "") {
    return (
      <>
        {label}
        {attempt !== null && (
          <span className="ml-1.5 text-[11px] text-[var(--muted)]">Name not recorded</span>
        )}
      </>
    )
  }
  const identity = providerIdentity(providerId)
  // The fanout group keeps its recorded label; it has no vendor identity.
  if (identity.id === "" || identity.id === AGGREGATED_PROVIDER) return <span className="whitespace-nowrap">{label}</span>
  return <ProviderBadge providerId={identity.id} name={identity.name} logoClassName="size-3.5" className="whitespace-nowrap" />
}

function hitCacheFacts(trace: TraceDetail): (Fact | false)[] {
  const sim = formatSimilarityPercent(trace.cacheSimilarity)
  return [
    trace.cacheOrigin !== undefined && ["Origin", formatCacheOriginLabel(trace.cacheOrigin)],
    (trace.cacheSavingsUsd ?? 0) > 0 && ["Est. avoided", <span title="Estimated upstream spend avoided; not an actual invoice reduction" className="font-medium text-[var(--accent-seafoam)]"><EstimatedMark /><span className="text-[var(--accent-seafoam)]">{formatCacheSavingsUsd(trace.cacheSavingsUsd)}</span></span>],
    (trace.cacheAgeSeconds !== undefined || trace.cachedAt !== undefined) && ["Age", <span title={trace.cachedAt}>{formatCacheAge(trace.cacheAgeSeconds, trace.cachedAt)}</span>],
    trace.cacheTtlRemainingSeconds !== undefined && ["Expires in", formatCacheDuration(trace.cacheTtlRemainingSeconds)],
    sim !== undefined && ["Similarity", sim],
  ]
}

function sourceFact(trace: TraceDetail): Fact | null {
  if (trace.error?.type === "cache_only_miss" && trace.cacheHitTier !== "bypass") {
    return ["Source", <span title="Not found in cache under Cached mode" className="whitespace-nowrap text-[var(--muted)]">Not in cache</span>]
  }
  return trace.cacheHitTier === undefined ? null : ["Source", <CacheTierBadge variant="value" tier={trace.cacheHitTier} bypassReason={trace.cacheBypassReason} />]
}

function cacheFacts(trace: TraceDetail, isCached: boolean): Fact[] {
  const bypass = trace.cacheBypassReason === "cache_mode_live" ? undefined : formatPolicyBypassReason(trace.cacheBypassReason)
  const facts: (Fact | false | null)[] = [
    sourceFact(trace),
    ...(isCached ? hitCacheFacts(trace) : []),
    trace.cacheHitTier !== "bypass" && trace.cacheCategory !== undefined && ["Category", formatVolatilityLabel(trace.cacheCategory)],
    trace.cacheMode !== undefined && ["Cache mode", formatCacheModeLabel(trace.cacheMode)],
    bypass !== undefined && ["Bypass reason", bypass],
  ]
  return facts.filter((fact): fact is Fact => Array.isArray(fact))
}

function billingFact(trace: TraceDetail): Fact | null {
  const hasBilling =
    trace.billed !== null ||
    trace.costUsd !== null ||
    trace.pendingMetering === true ||
    trace.nativeUnits !== undefined ||
    trace.outcome === "error"
  if (!hasBilling) return null
  const b = formatTraceBilling(trace.billed, trace.costUsd, trace.outcome, {
    nativeUnits: trace.nativeUnits,
    unitKind: trace.unitKind,
    costEstimated: trace.costEstimated,
    pendingMetering: trace.pendingMetering,
  })
  const cls = trace.pendingMetering ? "text-[var(--status-warning)]" : b.muted ? "text-[var(--muted)]" : undefined
  const value = <span className={cls}>{b.detailText}</span>
  return ["Charge", value, b.tooltip]
}

function billingAndRoutingFacts(trace: TraceDetail): Fact[] {
  const facts: Fact[] = []
  const charge = billingFact(trace)
  if (charge !== null) facts.push(charge)
  if (trace.routing !== null) {
    const routing = formatTraceRouting(trace.routing)
    const text = routing.providersText ? `${routing.modeLabel} · ${routing.providersText}` : routing.modeLabel
    facts.push(["Routing", text, routing.tooltip], ["Fallback", routing.fallbackLabel])
  }
  const retries = trace.retryCount ?? 0
  if (retries > 0) facts.push(["Retries", `${retries} ${retries === 1 ? "retry" : "retries"}`])
  return facts
}

function latencyFact(trace: TraceDetail, attempt: TraceProviderAttempt | null, isCached: boolean): Fact {
  const label = attempt === null ? "Total latency" : "Provider latency"
  const text = formatLatency(attempt === null ? trace.durationMs : attempt.durationMs)
  return [label, isCached ? <span className="font-medium text-[var(--accent-seafoam)]">{text}</span> : text]
}

/**
 * Telemetry rail for the detail dialog: status, identity, attribution,
 * latency, and count, then billing with routing and cache provenance, share one
 * full-width rail instead of floating as separate cards.
 * Scoped to one provider attempt, that attempt's own status, provider,
 * latency, and result count replace the trace totals and the scope is stated
 * beneath the rail.
 */
export function TraceDetailSummary({
  trace,
  attempt,
  accountId,
}: {
  trace: TraceDetail
  attempt: TraceProviderAttempt | null
  accountId?: string
}) {
  const isCached = attempt === null && isCacheHitTier(trace.cacheHitTier)
  const results = attempt === null ? trace.resultCount : attempt.resultCount
  return (
    <div className="min-w-0 space-y-1">
      <div className="min-w-0 overflow-hidden rounded-md border border-[var(--border-subtle)] bg-[var(--elevated)]">
        {factStrip([
          ["Status", <TraceStatusPill outcome={attempt?.outcome ?? trace.outcome} className="text-[12px]" />],
          [isCached ? "Originally from" : "Provider", providerCell(trace, attempt, isCached)],
          ["Initiated by", <TraceActorCell actor={trace.actor} accountId={accountId} />],
          latencyFact(trace, attempt, isCached),
          ["Results", results === null ? "—" : String(results)],
        ])}
        {attempt === null && factStrip(billingAndRoutingFacts(trace), "Billing and routing")}
        {attempt === null && factStrip(cacheFacts(trace, isCached), "Cache provenance")}
      </div>
      {attempt !== null && (
        <p className="text-[12px] text-[var(--muted)]">
          Showing this provider's response; the timeline covers the whole trace
        </p>
      )}
    </div>
  )
}
