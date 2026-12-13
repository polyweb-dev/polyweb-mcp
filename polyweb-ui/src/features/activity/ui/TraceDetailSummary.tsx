import type { ReactNode } from "react"
import { cn } from "cn"
import type { TraceDetail, TraceProviderAttempt } from "@/domains/activity"
import { providerIdentity } from "@/domains/providers"
import { formatBypassReason, formatCacheAge, formatCacheDuration, formatCacheModeLabel, formatCacheSavingsUsd, formatSimilarityPercent, formatVolatilityLabel, isCacheHitTier } from "@/shared/lib/cacheProvenance"
import { formatLatency } from "@/shared/lib/formatTime"
import { CacheTierBadge } from "@/shared/ui/CacheTierBadge"
import { ProviderBadge } from "@/shared/ui/ProviderBadge"
import { TraceActorCell } from "@/domains/activity"
import { TraceStatusPill } from "./TraceStatusPill"

const AGGREGATED_PROVIDER = "aggregated"

/**
 * Internal dividers: the rail reads as one strip, not four floating cards.
 * Two columns below `sm` (each row closed by a divider, none left orphaned),
 * four columns from `sm` up; every cell is the same height and shares the
 * dialog's single inset.
 */
function divider(index: number): string {
  return cn(
    index % 2 === 1 && "border-l",
    index >= 2 && "border-t",
    index % 3 === 0 ? "sm:border-l-0" : "sm:border-l",
    index >= 3 ? "sm:border-t" : "sm:border-t-0",
    index > 0 ? "lg:border-l" : "lg:border-l-0",
    "lg:border-t-0 border-[var(--hairline)]"
  )
}

function cell(label: string, value: ReactNode, index: number): ReactNode {
  return (
    <div key={label} className={cn("min-w-0 px-2.5 py-1.5 sm:px-3", divider(index))}>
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
  if (identity.id === "" || identity.id === AGGREGATED_PROVIDER) return <span>{label}</span>
  return <ProviderBadge providerId={identity.id} name={identity.name} logoClassName="size-3.5" />
}

function cacheFact(label: string, value: ReactNode): ReactNode {
  return (
    <div key={label} className="min-w-0">
      <dt className="text-[10px] leading-4 text-[var(--muted)]">{label}</dt>
      <dd className="min-w-0 text-[13px] leading-5 text-[var(--text-strong)] tnum [overflow-wrap:anywhere]">
        {value}
      </dd>
    </div>
  )
}

function hitCacheFacts(trace: TraceDetail): ReactNode[] {
  const items: ReactNode[] = []
  if ((trace.cacheSavingsUsd ?? 0) > 0) {
    items.push(cacheFact("Saved", <span className="font-medium text-[var(--accent-seafoam)]">{formatCacheSavingsUsd(trace.cacheSavingsUsd)}</span>))
  }
  if (trace.cacheAgeSeconds !== undefined || trace.cachedAt !== undefined) {
    items.push(cacheFact("Age", <span title={trace.cachedAt}>{formatCacheAge(trace.cacheAgeSeconds, trace.cachedAt)}</span>))
  }
  if (trace.cacheTtlRemainingSeconds !== undefined) {
    items.push(cacheFact("TTL left", formatCacheDuration(trace.cacheTtlRemainingSeconds)))
  }
  const similarity = formatSimilarityPercent(trace.cacheSimilarity)
  if (similarity !== undefined) items.push(cacheFact("Similarity", similarity))
  return items
}

function cacheProvenanceStrip(trace: TraceDetail, isCached: boolean): ReactNode {
  const items: ReactNode[] = []
  if (trace.cacheHitTier !== undefined) {
    items.push(cacheFact("Source", <CacheTierBadge variant="value" tier={trace.cacheHitTier} bypassReason={trace.cacheBypassReason} />))
  }
  if (isCached) items.push(...hitCacheFacts(trace))
  if (trace.cacheHitTier !== "bypass" && trace.cacheCategory !== undefined) {
    items.push(cacheFact("Category", formatVolatilityLabel(trace.cacheCategory)))
  }
  if (trace.cacheMode !== undefined) items.push(cacheFact("Cache mode", formatCacheModeLabel(trace.cacheMode)))
  const bypass = formatBypassReason(trace.cacheBypassReason)
  if (bypass !== undefined) items.push(cacheFact("Bypass reason", bypass))
  if (items.length === 0) return null
  return (
    <dl aria-label="Cache provenance" className="flex min-w-0 flex-wrap items-start gap-x-5 gap-y-1.5 border-t border-[var(--hairline)] px-2.5 py-1.5 sm:px-3">
      {items}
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
}: {
  trace: TraceDetail
  attempt: TraceProviderAttempt | null
}) {
  const isCached = attempt === null && isCacheHitTier(trace.cacheHitTier)
  const results = attempt === null ? trace.resultCount : attempt.resultCount
  return (
    <div className="min-w-0 space-y-1">
      <div className="min-w-0 overflow-hidden rounded-md border border-[var(--border-subtle)] bg-[var(--elevated)]">
        <dl className="grid min-w-0 grid-cols-2 sm:grid-cols-3 lg:grid-cols-5">
          {cell("Status", <TraceStatusPill outcome={attempt?.outcome ?? trace.outcome} />, 0)}
          {cell(isCached ? "Originally from" : "Provider", providerCell(trace, attempt, isCached), 1)}
          {cell("Initiated by", <TraceActorCell actor={trace.actor} />, 2)}
          {latencyCell(trace, attempt, isCached)}
          {cell("Results", results === null ? "—" : String(results), 4)}
        </dl>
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
