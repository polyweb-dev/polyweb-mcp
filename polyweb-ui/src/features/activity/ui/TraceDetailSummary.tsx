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
const SUMMARY_GRID =
  "grid min-w-0 grid-cols-2 sm:grid-cols-3 lg:grid-cols-[minmax(0,0.9fr)_minmax(0,1.35fr)_minmax(0,1.15fr)_minmax(0,0.95fr)_minmax(0,0.65fr)]"

/**
 * Internal dividers: the rail reads as one strip, not four floating cards.
 * Two columns below `sm`, three from `sm`, five from `lg` (each row closed by
 * a divider, none left orphaned); every cell is the same height and shares the
 * dialog's single inset. A cache-hit strip runs to seven facts, so every
 * breakpoint has to handle a wrapped row, not just the first one.
 */
function divider(index: number): string {
  return cn(
    index % 2 === 1 && "border-l",
    index >= 2 && "border-t",
    index % 3 === 0 ? "sm:border-l-0" : "sm:border-l",
    index >= 3 ? "sm:border-t" : "sm:border-t-0",
    index % 5 === 0 ? "lg:border-l-0" : "lg:border-l",
    index >= 5 ? "lg:border-t" : "lg:border-t-0",
    "border-[var(--hairline)]"
  )
}

function cell(label: string, value: ReactNode, index: number): ReactNode {
  return (
    <div key={label} className={cn("min-w-0 px-2.5 py-1.5 xl:px-3", divider(index))}>
      <dt className="text-[10px] leading-4 text-[var(--muted)]">{label}</dt>
      <dd className="min-w-0 text-[12px] leading-4 break-words text-[var(--text-strong)] tnum">{value}</dd>
    </div>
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

type CacheFact = readonly [label: string, value: ReactNode]

function cacheFact(label: string, value: ReactNode): CacheFact {
  return [label, value]
}

function hitCacheFacts(trace: TraceDetail): (CacheFact | false)[] {
  const sim = formatSimilarityPercent(trace.cacheSimilarity)
  return [
    trace.cacheOrigin !== undefined && cacheFact("Origin", formatCacheOriginLabel(trace.cacheOrigin)),
    (trace.cacheSavingsUsd ?? 0) > 0 && cacheFact("Est. avoided", (
      <span title="Estimated upstream spend avoided; not an actual invoice reduction" className="font-medium text-[var(--accent-seafoam)]">
        <EstimatedMark /><span className="text-[var(--accent-seafoam)]">{formatCacheSavingsUsd(trace.cacheSavingsUsd)}</span>
      </span>
    )),
    (trace.cacheAgeSeconds !== undefined || trace.cachedAt !== undefined) && cacheFact("Age", <span title={trace.cachedAt}>{formatCacheAge(trace.cacheAgeSeconds, trace.cachedAt)}</span>),
    trace.cacheTtlRemainingSeconds !== undefined && cacheFact("Expires in", formatCacheDuration(trace.cacheTtlRemainingSeconds)),
    sim !== undefined && cacheFact("Similarity", sim),
  ]
}

function sourceFact(trace: TraceDetail): CacheFact | null {
  if (trace.error?.type === "cache_only_miss" && trace.cacheHitTier !== "bypass") {
    return cacheFact("Source", <span title="Not found in cache under Cached mode" className="whitespace-nowrap text-[var(--muted)]">Not in cache</span>)
  }
  return trace.cacheHitTier === undefined ? null : cacheFact("Source", <CacheTierBadge variant="value" tier={trace.cacheHitTier} bypassReason={trace.cacheBypassReason} />)
}

function cacheProvenanceStrip(trace: TraceDetail, isCached: boolean): ReactNode {
  const bypass = trace.cacheBypassReason === "cache_mode_live" ? undefined : formatPolicyBypassReason(trace.cacheBypassReason)
  const items = [
    sourceFact(trace),
    ...(isCached ? hitCacheFacts(trace) : []),
    trace.cacheHitTier !== "bypass" && trace.cacheCategory !== undefined && cacheFact("Category", formatVolatilityLabel(trace.cacheCategory)),
    trace.cacheMode !== undefined && cacheFact("Cache mode", formatCacheModeLabel(trace.cacheMode)),
    bypass !== undefined && cacheFact("Bypass reason", bypass),
  ].filter((item): item is CacheFact => Array.isArray(item))
  if (items.length === 0) return null
  // Same grid, cell padding and type as the rows above, so the columns line up.
  return (
    <dl aria-label="Cache provenance" className={cn(SUMMARY_GRID, "border-t border-[var(--hairline)]")}>
      {items.map(([label, value], index) => (
        <div key={label} className={cn("min-w-0 px-2.5 py-1.5 xl:px-3", divider(index))}>
          <dt className="text-[10px] leading-4 text-[var(--muted)]">{label}</dt>
          <dd className="min-w-0 text-[12px] leading-4 text-[var(--text-strong)] tnum [overflow-wrap:anywhere]">{value}</dd>
        </div>
      ))}
    </dl>
  )
}

type MetaCell = readonly [label: string, value: ReactNode, spanClass: string, title?: string]

function billingCell(trace: TraceDetail, hasExtra: boolean): MetaCell | null {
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
  return ["Charge", value, hasExtra ? "lg:col-span-1" : "col-span-full", b.tooltip]
}

function routingCells(trace: TraceDetail, hasCharge: boolean, hasRetries: boolean): MetaCell[] {
  if (trace.routing === null) return []
  const routing = formatTraceRouting(trace.routing)
  const routingText = routing.providersText ? `${routing.modeLabel} · ${routing.providersText}` : routing.modeLabel
  return [
    ["Routing", routingText, hasCharge ? "lg:col-span-2" : "lg:col-span-3", routing.tooltip],
    ["Fallback", routing.fallbackLabel, hasRetries ? "lg:col-span-1" : "lg:col-span-2"],
  ]
}

function retriesCell(retries: number, hasRouting: boolean): MetaCell | null {
  if (retries <= 0) return null
  const label = `${retries} ${retries === 1 ? "retry" : "retries"}`
  return ["Retries", label, hasRouting ? "lg:col-span-1" : "lg:col-span-2"]
}

function billingAndRoutingStrip(trace: TraceDetail): ReactNode {
  const retries = trace.retryCount ?? 0
  const hasRouting = trace.routing !== null
  const charge = billingCell(trace, hasRouting || retries > 0)
  const retry = retriesCell(retries, hasRouting)
  const items: MetaCell[] = [
    ...(charge ? [charge] : []),
    ...routingCells(trace, charge !== null, retries > 0),
    ...(retry ? [retry] : []),
  ]
  if (items.length === 0) return null
  return (
    <dl aria-label="Billing and routing" className={cn(SUMMARY_GRID, "border-t border-[var(--hairline)]")}>
      {items.map(([label, value, spanClass, title], index) => (
        <div key={label} className={cn("min-w-0 px-2.5 py-1.5 xl:px-3", divider(index), spanClass)}>
          <dt className="text-[10px] leading-4 text-[var(--muted)]">{label}</dt>
          <dd title={title} className="min-w-0 text-[12px] leading-4 break-words text-[var(--text-strong)] tnum">{value}</dd>
        </div>
      ))}
    </dl>
  )
}

function latencyCell(trace: TraceDetail, attempt: TraceProviderAttempt | null, isCached: boolean): ReactNode {
  const label = attempt === null ? "Total latency" : "Provider latency"
  const text = formatLatency(attempt === null ? trace.durationMs : attempt.durationMs)
  return cell(label, isCached ? <span className="font-medium text-[var(--accent-seafoam)]">{text}</span> : text, 3)
}

/**
 * Telemetry rail for the detail dialog: status, identity, attribution,
 * latency, and count share one responsive rail (two cells below `sm`, three
 * from `sm` up, five on wide dialogs) instead of floating as separate cards.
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
        <dl className={SUMMARY_GRID}>
          {cell("Status", <TraceStatusPill outcome={attempt?.outcome ?? trace.outcome} />, 0)}
          {cell(isCached ? "Originally from" : "Provider", providerCell(trace, attempt, isCached), 1)}
          {cell("Initiated by", <TraceActorCell actor={trace.actor} accountId={accountId} />, 2)}
          {latencyCell(trace, attempt, isCached)}
          {cell("Results", results === null ? "—" : String(results), 4)}
        </dl>
        {attempt === null && billingAndRoutingStrip(trace)}
        {attempt === null && cacheProvenanceStrip(trace, isCached)}
      </div>
      {attempt !== null && (
        <p className="text-[12px] text-[var(--muted)]">
          Showing this provider's response; the timeline covers the whole trace
        </p>
      )}
    </div>
  )
}
