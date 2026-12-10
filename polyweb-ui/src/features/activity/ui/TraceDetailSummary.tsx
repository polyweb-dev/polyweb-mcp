import type { ReactNode } from "react"
import { cn } from "cn"
import type { TraceDetail, TraceProviderAttempt } from "@/domains/activity"
import {
  cacheTierBadgeClass,
  cacheTierTone,
  categoryLabel,
  formatCacheAge,
  formatCacheTierDetail,
  formatCacheTierLabel,
  formatUsdSavings,
  isCacheHitTier,
} from "@/domains/cache"
import { providerIdentity } from "@/domains/providers"
import { formatLatency } from "@/shared/lib/formatTime"
import { ProviderBadge } from "@/shared/ui/ProviderBadge"
import { Tag } from "@/shared/ui/Tag"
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
    index < 2 && "border-b sm:border-b-0",
    index > 0 && "sm:border-l",
    "border-[var(--border-subtle)]"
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
function providerCell(trace: TraceDetail, attempt: TraceProviderAttempt | null): ReactNode {
  const providerId = attempt === null ? trace.provider : attempt.providerId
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
  return (
    <ProviderBadge
      providerId={identity.id}
      name={identity.name}
      logoClassName="size-3.5"
      className="whitespace-nowrap"
    />
  )
}

function parseSavingsUsd(raw: string | null | undefined): string | null {
  if (!raw) return null
  const num = Number(raw)
  return Number.isFinite(num) && num > 0 ? formatUsdSavings(num) : null
}

function cacheSummaryNote(trace: TraceDetail, attempt: TraceProviderAttempt | null): ReactNode {
  const tier = trace.cacheHitTier
  if (attempt !== null || !tier || !isCacheHitTier(tier)) return null
  const age = trace.cacheAgeSeconds != null ? formatCacheAge(trace.cacheAgeSeconds) : null
  const savings = parseSavingsUsd(trace.cacheSavingsUsd)
  return (
    <div className="flex flex-wrap items-center gap-2 text-[12px] text-[var(--muted)] tnum">
      <Tag
        tone={cacheTierTone(tier)}
        title={formatCacheTierDetail(tier)}
        className={cacheTierBadgeClass(tier)}
      >
        {formatCacheTierLabel(tier)} cache
      </Tag>
      {age && <span>{age}</span>}
      {trace.cacheCategory && <span>· {categoryLabel(trace.cacheCategory)}</span>}
      {savings && <span className="text-[var(--accent-seafoam)]">· Saved {savings}</span>}
    </div>
  )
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
  const results = attempt === null ? trace.resultCount : attempt.resultCount
  return (
    <div className="min-w-0 space-y-1.5">
      <dl className="grid min-w-0 grid-cols-2 overflow-hidden rounded-md border border-[var(--border-subtle)] bg-[var(--elevated)] divide-x divide-y divide-[var(--muted)] sm:grid-cols-3 sm:divide-y-0 lg:grid-cols-5 lg:divide-y-0">
        {cell("Status", <TraceStatusPill outcome={attempt?.outcome ?? trace.outcome} />, 0)}
        {cell("Provider", providerCell(trace, attempt), 1)}
        {cell("Initiated by", <TraceActorCell actor={trace.actor} />, 2)}
        {cell(
          attempt === null ? "Total latency" : "Provider latency",
          formatLatency(attempt === null ? trace.durationMs : attempt.durationMs),
          3
        )}
        {cell("Results", results === null ? "—" : String(results), 4)}
      </dl>
      {cacheSummaryNote(trace, attempt)}
      {attempt !== null && (
        <p className="text-[12px] text-[var(--muted)]">
          Showing this provider's response; the timeline covers the whole trace
        </p>
      )}
    </div>
  )
}
