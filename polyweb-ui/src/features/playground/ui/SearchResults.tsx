import { useState } from "react"
import type { ReactNode } from "react"
import { searchTraceRef } from "@/domains/execution"
import type { SearchIntentRoutingInfo, SearchResponse, SearchTraceRef } from "@/domains/execution"
import { getProviderPrices, providerIdentity } from "@/domains/providers"
import { useScopedResource } from "@/shared/lib/useScopedResource"
import { formatLatency } from "@/shared/lib/formatTime"
import { Button } from "@/shared/ui/button"
import { CacheTierBadge } from "@/shared/ui/CacheTierBadge"
import { formatCacheAge, formatCacheSavingsUsd, type ResponseCacheInfo } from "@/shared/lib/cacheProvenance"
import { InspectorSplitPane } from "@/shared/ui/InspectorSplitPane"
import { ProviderBadge } from "@/shared/ui/ProviderBadge"
import type { RenderTraceDetails } from "../model/traceDetailsSlot"
import type { PlaygroundController } from "../model/usePlaygroundController"
import { usageTelemetry } from "../model/usageTelemetry"
import { fallbackNote } from "../model/fallbackNote"
import { ResultCard } from "./ResultCard"
import { ResultInspector } from "./ResultInspector"
import { WaterfallPanel } from "./WaterfallPanel"

export interface SearchResultsProps {
  controller: PlaygroundController
  result: SearchResponse
  renderTraceDetails: RenderTraceDetails
}

/** One label/value pair of the telemetry bar. */
function telemetryItem(label: string, value: ReactNode): ReactNode {
  return (
    <div className="flex items-center gap-2 whitespace-nowrap">
      <span>{label}</span>
      <span className="font-medium text-[var(--text-strong)]">{value}</span>
    </div>
  )
}

/** Who answered: the provider's logo and name, or the fused provider count. */
function resolvedBy(search: SearchResponse): ReactNode {
  if (search.selectedProviderId === "aggregated") {
    return <span>All providers ({search.participatingProviders?.length ?? "multiple"} fused)</span>
  }
  const identity = providerIdentity(search.selectedProviderId)
  return <ProviderBadge providerId={identity.id} name={identity.name} logoClassName="size-3.5" />
}

function hasMixedSources(search: SearchResponse): boolean {
  const c = search.cache
  if (c && c.cachedItemCount > 0 && c.liveItemCount > 0) return true
  const n = search.results.filter((item) => item.cache?.cached === true).length
  return n > 0 && n < search.results.length
}

const hasCacheSavings = (cache?: ResponseCacheInfo): boolean => cache?.cached === true && (cache.estimatedSavingsUsd ?? 0) > 0

function cacheSourceNode(cache: ResponseCacheInfo): ReactNode {
  const mixed = cache.cachedItemCount > 0 && cache.liveItemCount > 0
  return (
    <span className="inline-flex items-center gap-1.5">
      <CacheTierBadge variant="value" tier={cache.tier} bypassReason={cache.bypassReason} similarity={cache.similarity} title={cache.matchedQuery} />
      {mixed && <span className="text-[12px] font-normal text-[var(--muted)]">{cache.cachedItemCount}/{cache.cachedItemCount + cache.liveItemCount} cached</span>}
    </span>
  )
}

/** Providers the route passed over before this live answer, when any. */
function fallbackItem(search: SearchResponse, cached: boolean): ReactNode {
  const note = cached ? null : fallbackNote(search)
  return note === null ? null : telemetryItem("Fell back from", note)
}

function formatVerticalLabel(searchType: string): string {
  return searchType.length === 0 ? searchType : searchType[0]!.toUpperCase() + searchType.slice(1)
}

function intentRoutingTitle(intent: SearchIntentRoutingInfo): string | undefined {
  const parts = [
    intent.model,
    intent.latencyMs !== undefined ? formatLatency(intent.latencyMs) : undefined,
    intent.fallbackReason ? `fallback: ${intent.fallbackReason}` : undefined,
  ].filter((part): part is string => part !== undefined)
  return parts.length > 0 ? parts.join(" · ") : undefined
}

function intentRoutingNode(intent: SearchIntentRoutingInfo): ReactNode {
  const vertical = formatVerticalLabel(intent.selectedSearchType)
  const detail = intent.fallbackReason
    ? `${vertical} (fallback)`
    : intent.confidence !== undefined
      ? `${vertical} · ${Math.round(intent.confidence * 100)}%`
      : vertical
  return <span title={intentRoutingTitle(intent)}>{detail}</span>
}

function cacheAgeItem(cache?: ResponseCacheInfo): ReactNode {
  if (cache?.cached !== true) return null
  if (cache.ageSeconds === undefined && cache.cachedAt === undefined) return null
  return telemetryItem("Age", <span title={cache.cachedAt}>{formatCacheAge(cache.ageSeconds, cache.cachedAt)}</span>)
}

function renderTelemetryItems(activeSearch: SearchResponse, usage: { label: string; value: string }): ReactNode {
  const cache = activeSearch.cache
  const isCached = cache?.cached === true
  const intent = activeSearch.intentRouting
  return (
    <div className="flex min-w-0 flex-1 flex-wrap items-center gap-x-4 gap-y-1.5 xl:gap-x-6 tnum">
      {telemetryItem("Latency", <span className={isCached ? "text-[var(--accent-seafoam)]" : undefined}>{formatLatency(activeSearch.executionTimeMs)}</span>)}
      {hasCacheSavings(cache)
        ? telemetryItem("Saved", <span className="text-[var(--accent-seafoam)]">{formatCacheSavingsUsd(cache?.estimatedSavingsUsd)}</span>)
        : telemetryItem(usage.label, usage.value)}
      {telemetryItem(isCached ? "Originally from" : "Resolved by", resolvedBy(activeSearch))}
      {fallbackItem(activeSearch, isCached)}
      {intent && telemetryItem("Intent", intentRoutingNode(intent))}
      {cache && telemetryItem("Source", cacheSourceNode(cache))}
      {cacheAgeItem(cache)}
    </div>
  )
}

/** Widescreen search results: telemetry bar with View details, list + inspector. */
export function SearchResults({ controller, result: activeSearch, renderTraceDetails }: SearchResultsProps) {
  // The open popup keeps the trace of the result the user clicked, even when
  // a search that was still running replaces the results underneath it.
  const [openTrace, setOpenTrace] = useState<SearchTraceRef | null>(null)
  const {
    selectedResultForPreview,
    setSelectedResultForPreview,
    isSearching,
    isFetching,
    canFetch,
    handleFetchResult,
  } = controller
  const needsPrice = !hasCacheSavings(activeSearch.cache) && activeSearch.costUnitKind !== "USD" && activeSearch.costUnitKind !== "FREE" &&
    activeSearch.selectedProviderId !== "aggregated"
  const prices = useScopedResource({
    scopeKey: activeSearch.selectedProviderId,
    load: getProviderPrices,
    enabled: needsPrice,
  })
  const price = prices.status === "ready" ? prices.data.find((item) =>
    providerIdentity(item.providerType).id === providerIdentity(activeSearch.selectedProviderId).id) : undefined
  const usage = usageTelemetry(activeSearch, price)
  const mixedSources = hasMixedSources(activeSearch)
  const showAttribution = new Set(activeSearch.results.flatMap((result) =>
    (result.sources?.length ? result.sources : [result.providerId]).map((id) => providerIdentity(id).id)
  )).size > 1
  return (
    <div className="space-y-6 pt-2">
      <div className="flex items-center justify-between gap-x-3 rounded-xl border border-[var(--border-subtle)] bg-[var(--elevated)] py-2 pl-4 pr-2 text-[13px] text-[var(--muted)]">
        {renderTelemetryItems(activeSearch, usage)}

        <Button
          type="button"
          variant="ghost"
          size="form"
          className="shrink-0"
          aria-haspopup="dialog"
          onClick={() => setOpenTrace(searchTraceRef(activeSearch))}
        >
          View details
        </Button>
      </div>

      {openTrace !== null && renderTraceDetails({ ...openTrace, onClose: () => setOpenTrace(null) })}

      {/* Master/detail: results list beside the inspector and live telemetry.
          The split geometry is shared with the Activity dialog. */}
      <InspectorSplitPane
        primaryLabel="Returned results"
        detailLabel="Result inspector and execution waterfall"
        primary={
          <div className="min-w-0 space-y-3">
            <p className="pb-1 text-[13px] text-[var(--muted)]">
              Returned results ({activeSearch.results.length})
            </p>

            <div className="space-y-2">
              {activeSearch.results.map((res) => (
                <ResultCard
                  key={res.id}
                  result={res}
                  selected={selectedResultForPreview?.id === res.id}
                  isSearching={isSearching}
                  isFetching={isFetching}
                  canFetch={canFetch}
                  showAttribution={showAttribution}
                  mixedSources={mixedSources}
                  onSelect={setSelectedResultForPreview}
                  onFetch={(selected) => void handleFetchResult(selected)}
                />
              ))}
            </div>
          </div>
        }
        detail={
          <div className="min-w-0 space-y-6">
            <ResultInspector result={selectedResultForPreview} responseCache={activeSearch.cache} mixedSources={mixedSources} />

            {/* Waterfall Latency Diagnostics */}
            {activeSearch?.waterfall && activeSearch.waterfall.length > 0 && (
              <WaterfallPanel
                // A new answer remounts the panel, so its bars replay on every search.
                key={activeSearch.traceId ?? activeSearch.timestamp}
                waterfall={activeSearch.waterfall}
                cache={activeSearch.cache}
              />
            )}
          </div>
        }
      />
    </div>
  )
}
