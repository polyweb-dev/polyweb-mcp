import { useState, type ReactNode } from "react"
import { searchTraceRef, type FetchResponse, type SearchTraceRef } from "@/domains/execution"
import { providerIdentity } from "@/domains/providers"
import { formatLatency } from "@/shared/lib/formatTime"
import { Button } from "@/shared/ui/button"
import { CacheTierBadge } from "@/shared/ui/CacheTierBadge"
import {
  formatCacheAge,
  formatCacheDuration,
  formatCacheOriginLabel,
  formatCacheSavingsUsd,
  formatVolatilityLabel,
  type ResponseCacheInfo,
} from "@/shared/lib/cacheProvenance"
import { EstimatedMark } from "@/shared/ui/EstimatedMark"
import { ProviderBadge } from "@/shared/ui/ProviderBadge"
import { documentSizeText } from "../model/documentSize"
import { extractSafeMetadataFacts, formatPlatformLabel, formatSlugLabel } from "../model/scrapecreatorsCatalog"
import type { RenderTraceDetails } from "../model/traceDetailsSlot"
import { usageTelemetry } from "../model/usageTelemetry"
import { WaterfallPanel } from "./WaterfallPanel"

export interface FetchResultProps {
  result: FetchResponse
  copied: boolean
  onCopy: (markdown: string) => void
  renderTraceDetails?: RenderTraceDetails
  onLoadNextPage?: (cursor: string) => void
  nextPageDisabled?: boolean
}

const SKIPPED_DOC_META_KEYS = new Set([
  "sources",
  "raw",
  "markdown",
  "content",
  "next_cursor",
  "cursor",
  "platform",
  "resource",
  "route_id",
])

/** One label/value row of the document facts. */
function factRow(label: string, value: ReactNode, last = false): ReactNode {
  return (
    <div key={label} className={`flex items-center justify-between gap-3 py-1.5 ${last ? "" : "border-b border-[var(--hairline)]"}`}>
      <span>{label}</span>
      {value}
    </div>
  )
}

const categoryRow = (cache: ResponseCacheInfo): ReactNode =>
  cache.tier !== "bypass" && cache.category !== undefined
    ? factRow("Category", <span className="text-[var(--text-strong)]">{formatVolatilityLabel(cache.category)}</span>)
    : null

function cacheDetailRows(cache: ResponseCacheInfo): ReactNode[] {
  if (!cache.cached) return [categoryRow(cache)].filter(Boolean)
  const hasAge = cache.ageSeconds !== undefined || cache.cachedAt !== undefined
  return [
    cache.origin !== undefined ? factRow("Cache origin", <span className="text-[var(--text-strong)]">{formatCacheOriginLabel(cache.origin)}</span>) : null,
    hasAge ? factRow("Age", <span className="text-[var(--text-strong)] tnum" title={cache.cachedAt}>{formatCacheAge(cache.ageSeconds, cache.cachedAt)}</span>) : null,
    cache.ttlRemainingSeconds !== undefined ? factRow("Expires in", <span className="text-[var(--text-strong)] tnum">{formatCacheDuration(cache.ttlRemainingSeconds)}</span>) : null,
    categoryRow(cache),
    (cache.estimatedSavingsUsd ?? 0) > 0 ? factRow("Est. avoided", (
      <span title="Estimated upstream spend avoided; not an actual invoice reduction" className="text-[var(--accent-seafoam)] font-medium tnum">
        <EstimatedMark /><span>{formatCacheSavingsUsd(cache.estimatedSavingsUsd)}</span>
      </span>
    )) : null,
  ].filter(Boolean)
}

function fetchChargeRow(activeFetch: FetchResponse): ReactNode {
  if (activeFetch.cache?.cached && activeFetch.cache.origin !== "upstream") return null
  const showCharge =
    activeFetch.pendingMetering ||
    activeFetch.costUsd !== undefined ||
    activeFetch.costUnitKind === "USD" ||
    activeFetch.costUnitKind === "FREE"
  if (!showCharge) return null
  const telemetry = usageTelemetry(activeFetch, undefined, "fetch")
  if (telemetry.value === "—") return null
  return factRow(
    "Charge",
    <span className={activeFetch.pendingMetering ? "text-[var(--status-warning)] font-medium" : "text-[var(--text-strong)] tnum"}>
      {telemetry.value}
    </span>,
  )
}

function fetchRouteText(activeFetch: FetchResponse): string | null {
  const meta = activeFetch.providerMetadata
  if (!meta?.platform) return null
  const plat = formatPlatformLabel(meta.platform)
  return meta.resource ? `${plat} · ${formatSlugLabel(meta.resource)}` : plat
}

function renderMetadataCard(activeFetch: FetchResponse): ReactNode {
  const cache = activeFetch.cache
  const isCached = cache?.cached === true
  const provider = providerIdentity(activeFetch.document.providerId)
  const routeText = fetchRouteText(activeFetch)
  const extraMeta = extractSafeMetadataFacts(activeFetch.document.metadata, SKIPPED_DOC_META_KEYS)
  const retries = activeFetch.retryCount ?? 0
  return (
    <div className="lg:col-span-5 xl:col-span-4 min-w-0 p-4 rounded-lg border border-[var(--border-subtle)] bg-[var(--elevated)] space-y-3">
      <div>
        <span className="mb-1 block text-[12px] text-[var(--muted)]">Document metadata</span>
        <h3 className="text-[16px] font-medium text-[var(--text-strong)] leading-snug [overflow-wrap:anywhere]">
          {activeFetch.document.title}
        </h3>
      </div>
      <div className="text-[13px] text-[var(--muted)]">
        <div className="pb-2">
          <span className="text-[12px] block mb-1">Source URL</span>
          <a href={activeFetch.document.url} target="_blank" rel="noreferrer" className="fs-link mono block text-[12px] break-all">
            {activeFetch.document.url}
          </a>
        </div>
        {cache && factRow("Source", <CacheTierBadge variant="value" tier={cache.tier} bypassReason={cache.bypassReason} />)}
        {factRow(isCached ? "Originally from" : "Provider", <ProviderBadge providerId={provider.id} name={provider.name} className="text-[var(--text)]" logoClassName="size-3.5" />)}
        {routeText !== null && factRow("Route", <span className="text-[var(--text-strong)]">{routeText}</span>)}
        {fetchChargeRow(activeFetch)}
        {retries > 0 && factRow("Retries", <span className="text-[var(--text-strong)] tnum">{retries}</span>)}
        {cache ? cacheDetailRows(cache) : null}
        {factRow("Content length", <span className="text-[var(--text)] tnum">{documentSizeText(new TextEncoder().encode(activeFetch.document.content).length)}</span>)}
        {factRow("Latency", <span className={`tnum ${isCached ? "font-medium text-[var(--accent-seafoam)]" : "text-[var(--text)]"}`}>{formatLatency(activeFetch.executionTimeMs)}</span>, extraMeta.length === 0)}
        {extraMeta.map(([label, val], idx) =>
          factRow(label, <span className="text-[var(--text)] text-right [overflow-wrap:anywhere]">{val}</span>, idx === extraMeta.length - 1),
        )}
      </div>
    </div>
  )
}

interface MarkdownPaneArgs {
  markdown: string
  copied: boolean
  onCopy: (markdown: string) => void
  nextCursor: string | null
  onLoadNextPage?: (cursor: string) => void
  nextPageDisabled?: boolean
  onOpenTrace?: () => void
}

function renderMarkdownPane({
  markdown, copied, onCopy, nextCursor, onLoadNextPage, nextPageDisabled, onOpenTrace,
}: MarkdownPaneArgs): ReactNode {
  return (
    <div className="lg:col-span-7 xl:col-span-8 min-w-0 p-5 rounded-lg border border-[var(--border-subtle)] bg-[var(--elevated)] space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2 pb-3 border-b border-[var(--border-subtle)]">
        <span className="text-[13px] font-medium text-[var(--text-strong)]">Parsed markdown</span>
        <div className="flex items-center gap-2">
          {onOpenTrace && (
            <Button type="button" variant="ghost" size="form" aria-haspopup="dialog" onClick={onOpenTrace}>
              View details
            </Button>
          )}
          <Button type="button" variant="outline" size="form" onClick={() => onCopy(markdown)}>
            {copied ? "Copied" : "Copy markdown"}
          </Button>
        </div>
      </div>
      {nextCursor && onLoadNextPage && (
        <div data-testid="fetch-continuation-bar" className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-[var(--border-subtle)] bg-[var(--surface)] px-3 py-2 text-[12px]">
          <span className="text-[var(--muted)]">More items available via continuation cursor</span>
          <Button type="button" variant="outline" size="sm" disabled={nextPageDisabled} onClick={() => onLoadNextPage(nextCursor)}>
            Load next page
          </Button>
        </div>
      )}
      <pre className="p-4 rounded-md bg-[var(--surface)] border border-[var(--border-subtle)] text-[13px] text-[var(--text)] whitespace-pre-wrap [overflow-wrap:anywhere] leading-relaxed max-h-[600px] overflow-auto">
        {markdown}
      </pre>
    </div>
  )
}

function renderFetchWaterfall(activeFetch: FetchResponse): ReactNode {
  const rows = activeFetch.waterfall
  if (!rows || rows.length === 0) return null
  return <WaterfallPanel key={activeFetch.traceId ?? activeFetch.timestamp} waterfall={rows} cache={activeFetch.cache} />
}

/** Fetch result: document facts beside the parsed markdown document. */
export function FetchResult({
  result: activeFetch, copied, onCopy, renderTraceDetails, onLoadNextPage, nextPageDisabled,
}: FetchResultProps) {
  const [openTrace, setOpenTrace] = useState<SearchTraceRef | null>(null)
  const onOpenTrace = renderTraceDetails ? () => setOpenTrace(searchTraceRef(activeFetch)) : undefined
  return (
    <div className="space-y-4 pt-2">
      <div className="grid grid-cols-1 lg:grid-cols-12 gap-6 xl:gap-8 items-start">
        {renderMetadataCard(activeFetch)}
        {renderMarkdownPane({
          markdown: activeFetch.document.markdown,
          copied, onCopy,
          nextCursor: activeFetch.providerMetadata?.nextCursor ?? null,
          onLoadNextPage, nextPageDisabled, onOpenTrace,
        })}
      </div>
      {renderFetchWaterfall(activeFetch)}
      {openTrace !== null && renderTraceDetails?.({ ...openTrace, onClose: () => setOpenTrace(null) })}
    </div>
  )
}
