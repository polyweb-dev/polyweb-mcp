import type { ReactNode } from "react"
import { Fragment, useState } from "react"
import { cn } from "cn"
import { ChevronRight } from "lucide-react"
import type { TraceSummary } from "@/domains/activity"
import { providerIdentity } from "@/domains/providers"
import { formatCacheAge, formatCacheSavingsUsd, formatCacheTierDetail, formatPolicyBypassReason, isCacheHitTier } from "@/shared/lib/cacheProvenance"
import { formatDateTime, formatLatency, formatRelativeTime } from "@/shared/lib/formatTime"
import { CacheTierBadge } from "@/shared/ui/CacheTierBadge"
import { ProviderBadge } from "@/shared/ui/ProviderBadge"
import { formatTraceBilling, formatTraceErrorDisplay } from "../model/traceRowPresentation"
import type { TraceLoadState } from "../model/useActivityController"
import { ActivityProviderRows } from "./ActivityProviderRows"
import { ActivityRowAction } from "./ActivityRowAction"
import { TraceActorCell } from "@/domains/activity"
import { TraceStatusPill } from "./TraceStatusPill"

const AGGREGATED_PROVIDER = "aggregated"

const COLUMNS = [
  { label: "Time", className: "" },
  { label: "Operation", className: "" },
  { label: "Provider", className: "" },
  { label: "Initiated by", className: "" },
  { label: "Status", className: "" },
  { label: "Charge", className: "text-right" },
  { label: "Latency", className: "text-right" },
  { label: "Results", className: "text-right" },
]

function timeLabel(startedAt: string, now: number): string {
  const parsed = new Date(startedAt)
  return Number.isNaN(parsed.getTime()) ? "—" : formatRelativeTime(parsed.getTime(), now)
}

function operationLabel(summary: TraceSummary): string {
  if (summary.operation === "search") return "Search"
  if (summary.operation === "fetch") return "Fetch"
  return "—"
}

function resultLabel(summary: TraceSummary): string {
  return summary.resultCount === null ? "—" : String(summary.resultCount)
}

/** Chevron disclosure for an all-providers row: discloses one provider per call. */
function providerExpander(
  time: string,
  expanded: boolean,
  panelId: string,
  onToggle: () => void
): ReactNode {
  return (
    <button
      type="button"
      aria-expanded={expanded}
      aria-controls={panelId}
      onClick={(event) => {
        // Row click and expander click are different intents.
        event.stopPropagation()
        onToggle()
      }}
      className="relative z-10 inline-flex size-5 items-center justify-center rounded-sm text-[var(--muted)] transition-colors hover:bg-[var(--raised)] hover:text-[var(--text-strong)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--signal)]/40"
    >
      <ChevronRight
        aria-hidden="true"
        className={`size-3.5 transition-transform motion-reduce:transition-none ${
          expanded ? "rotate-90" : ""
        }`}
      />
      <span className="sr-only">
        {expanded ? "Hide" : "Show"} provider responses for {time}
      </span>
    </button>
  )
}

/**
 * The list identity cell: a logo and catalog name for a specific provider, the
 * plain label for the fanout group or for a trace that named no provider.
 */
function providerValue(summary: TraceSummary, isCached: boolean): ReactNode {
  const providerId = (isCached && summary.cacheSourceProvider) || summary.provider
  if (providerId === null || providerId === "" || providerId === AGGREGATED_PROVIDER) {
    return <span className="whitespace-nowrap">{summary.providerLabel}</span>
  }
  const identity = providerIdentity(providerId)
  if (identity.id === "") return <span className="whitespace-nowrap">{summary.providerLabel}</span>
  return <ProviderBadge providerId={identity.id} name={identity.name} logoClassName="size-3.5" className="whitespace-nowrap" />
}

function hitTooltip(summary: TraceSummary): string {
  const parts = [formatCacheTierDetail(summary.cacheHitTier ?? "exact")]
  if (summary.cacheAgeSeconds !== undefined || summary.cachedAt !== undefined) {
    parts.push(`age ${formatCacheAge(summary.cacheAgeSeconds, summary.cachedAt)}`)
  }
  if ((summary.cacheSavingsUsd ?? 0) > 0) parts.push(`est. avoided ${formatCacheSavingsUsd(summary.cacheSavingsUsd)} (not invoice reduction)`)
  return parts.join(", ")
}

function cacheProvenanceNote(summary: TraceSummary): ReactNode {
  const tier = summary.cacheHitTier
  const policyBypass = formatPolicyBypassReason(summary.cacheBypassReason)
  if (summary.error?.type === "cache_only_miss") {
    return tier === "bypass"
      ? <CacheTierBadge variant="value" tier="bypass" bypassReason={summary.cacheBypassReason} title={policyBypass} />
      : <span title="Not found in cache under Cached mode" className="whitespace-nowrap text-[var(--muted)]">Not in cache</span>
  }
  if (isCacheHitTier(tier)) {
    return <CacheTierBadge variant="value" tier={tier} similarity={summary.cacheSimilarity} title={hitTooltip(summary)} />
  }
  if (tier === "bypass" && policyBypass && summary.cacheBypassReason !== "cache_mode_live") {
    return <CacheTierBadge variant="value" tier={tier} bypassReason={summary.cacheBypassReason} title={policyBypass} />
  }
  return null
}

function providerCell(options: TraceRowOptions, isCached: boolean): ReactNode {
  const { summary, time, expanded, panelId, onToggleProviders } = options
  const hideEmptyProvider = summary.error?.type === "cache_only_miss" && !summary.provider
  return (
    <span className="inline-flex flex-nowrap items-center gap-x-2">
      {summary.provider === AGGREGATED_PROVIDER &&
        providerExpander(time, expanded, panelId, () => onToggleProviders(summary.traceId))}
      {!hideEmptyProvider && providerValue(summary, isCached)}
      {cacheProvenanceNote(summary)}
    </span>
  )
}

function statusCell(summary: TraceSummary): ReactNode {
  const display = summary.error && summary.error.type !== "cache_only_miss" ? formatTraceErrorDisplay(summary.error) : null
  const retries = summary.retryCount ?? 0
  if (display === null) {
    if (retries === 0) return <TraceStatusPill outcome={summary.outcome} />
    return (
      <span className="inline-flex flex-wrap items-center gap-1.5">
        <TraceStatusPill outcome={summary.outcome} />
        <span className="text-[11px] text-[var(--muted)] tnum">
          {retries} {retries === 1 ? "retry" : "retries"}
        </span>
      </span>
    )
  }
  // The message is truncated on screen, so the tooltip carries it in
  // full, with the hint after it rather than in place of it.
  const title = display.hint === null ? display.message : `${display.message} — ${display.hint}`
  return (
    <span className="flex min-w-0 max-w-[180px] flex-col leading-4 xl:max-w-[310px]">
      <span className="inline-flex items-center gap-1.5">
        <TraceStatusPill outcome={summary.outcome} />
        {retries > 0 && <span className="text-[11px] text-[var(--muted)] tnum">{retries} {retries === 1 ? "retry" : "retries"}</span>}
      </span>
      <span title={title} className="truncate text-[11px] text-[color-mix(in_srgb,var(--status-danger)_78%,var(--text))]">
        {display.message}
      </span>
    </span>
  )
}

function chargeCell(summary: TraceSummary): ReactNode {
  const b = formatTraceBilling(summary.billed, summary.costUsd, summary.outcome, {
    nativeUnits: summary.nativeUnits,
    unitKind: summary.unitKind,
    costEstimated: summary.costEstimated,
    pendingMetering: summary.pendingMetering,
  })
  if (b.srLabel !== null) {
    return (
      <span title={b.tooltip} className="whitespace-nowrap text-[var(--text)]">
        <span aria-hidden="true">{b.primary}</span><span className="sr-only">{b.srLabel}</span>
      </span>
    )
  }
  const primaryTone = summary.pendingMetering
    ? "text-[var(--status-warning)]"
    : b.muted
      ? "text-[var(--muted)]"
      : "text-[var(--text-strong)]"
  if (b.secondary === null) {
    return <span title={b.tooltip} className={cn("whitespace-nowrap", primaryTone)}>{b.primary}</span>
  }
  return (
    <span title={b.tooltip} className="inline-flex items-baseline gap-1.5 whitespace-nowrap">
      <span className={primaryTone}>{b.primary}</span>{" "}
      <span className="text-[11px] text-[var(--text)]">{b.secondary}</span>
    </span>
  )
}

interface TraceRowOptions {
  summary: TraceSummary
  accountId?: string
  time: string
  expanded: boolean
  panelId: string
  onSelect: (traceId: string) => void
  onToggleProviders: (traceId: string) => void
}

function traceRow(options: TraceRowOptions): ReactNode {
  const { summary, accountId, time, onSelect } = options
  const isCached = isCacheHitTier(summary.cacheHitTier)
  const savedTitle = isCached && (summary.cacheSavingsUsd ?? 0) > 0
    ? `Est. avoided ${formatCacheSavingsUsd(summary.cacheSavingsUsd)} (not invoice reduction)`
    : undefined
  return (
    <tr onClick={() => onSelect(summary.traceId)} className="relative cursor-pointer">
      <td className="tnum whitespace-nowrap text-[var(--muted)]" title={formatDateTime(summary.startedAt)}>{time}</td>
      <td className="whitespace-nowrap">{operationLabel(summary)}</td>
      <td className="fs-cell-strong whitespace-nowrap">{providerCell(options, isCached)}</td>
      <td className="text-[var(--muted)]"><TraceActorCell actor={summary.actor} accountId={accountId} /></td>
      <td>{statusCell(summary)}</td>
      <td className="tnum whitespace-nowrap text-right">{chargeCell(summary)}</td>
      <td className={cn("tnum whitespace-nowrap text-right", isCached && "font-medium text-[var(--accent-seafoam)]")} title={savedTitle}>
        {formatLatency(summary.durationMs)}
      </td>
      <td className="tnum text-right text-[var(--muted)]">{resultLabel(summary)}</td>
      <td className="fs-cell-actions">
        <ActivityRowAction onOpen={() => onSelect(summary.traceId)} />
      </td>
    </tr>
  )
}

export interface ActivityListProps {
  summaries: TraceSummary[]
  accountId?: string
  expandedTraceId: string | null
  detailsById: Readonly<Record<string, TraceLoadState>>
  onSelect: (traceId: string) => void
  onToggleProviders: (traceId: string) => void
  onInspect: (traceId: string, providerSpanId: string) => void
  onRetry: (traceId: string) => void
}

/**
 * Activity list: one scannable row per trace on the shared table. The whole
 * row opens the trace; its trailing chevron is the row's button, so the detail
 * is reachable by keyboard with a visible focus ring. A fanout trace ("All
 * providers") can disclose its per-provider attempts inline.
 */
export function ActivityList({
  summaries,
  accountId,
  expandedTraceId,
  detailsById,
  onSelect,
  onToggleProviders,
  onInspect,
  onRetry,
}: ActivityListProps) {
  const [now] = useState(Date.now)
  return (
    <div className="fs-panel relative min-w-0 overflow-x-auto">
      <table aria-label="Activity" className="fs-table max-xl:[&>thead>tr>th]:px-1.5 max-xl:[&>thead>tr>th:nth-last-child(2)]:w-[1%] max-xl:[&>thead>tr>th:nth-last-child(2)]:px-1 max-xl:[&>tbody>tr>td:not(.fs-cell-actions):not(.pl-8)]:px-1.5 max-xl:[&>tbody>tr>td:nth-last-child(2)]:w-[1%] max-xl:[&>tbody>tr>td:nth-last-child(2)]:px-1 max-xl:[&>tbody>tr>td.fs-cell-actions]:pl-0.5 max-xl:[&>tbody>tr>td.fs-cell-actions]:pr-1.5">
        <thead>
          <tr>
            {COLUMNS.map((column) => (
              <th key={column.label} scope="col" className={column.className}>
                {column.label}
              </th>
            ))}
            <th scope="col" className="fs-cell-actions">
              <span className="sr-only">Actions</span>
            </th>
          </tr>
        </thead>
        <tbody>
          {summaries.map((summary) => {
            const expanded = expandedTraceId === summary.traceId
            const panelId = `trace-providers-${summary.traceId}`
            return (
              <Fragment key={summary.traceId}>
                {traceRow({
                  summary,
                  accountId,
                  time: timeLabel(summary.startedAt, now),
                  expanded,
                  panelId,
                  onSelect,
                  onToggleProviders,
                })}
                {expanded && (
                  <ActivityProviderRows
                    rowId={panelId}
                    state={detailsById[summary.traceId]}
                    onInspect={(providerSpanId) => onInspect(summary.traceId, providerSpanId)}
                    onRetry={() => onRetry(summary.traceId)}
                  />
                )}
              </Fragment>
            )
          })}
        </tbody>
      </table>
    </div>
  )
}
