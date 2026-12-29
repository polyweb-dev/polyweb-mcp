import type { ReactNode } from "react"
import type { FetchResponse } from "@/domains/execution"
import { providerIdentity } from "@/domains/providers"
import { formatLatency } from "@/shared/lib/formatTime"
import { Button } from "@/shared/ui/button"
import { CacheTierBadge } from "@/shared/ui/CacheTierBadge"
import { EstimatedMark } from "@/shared/ui/EstimatedMark"
import { formatCacheAge, formatCacheDuration, formatCacheSavingsUsd, formatVolatilityLabel, type ResponseCacheInfo } from "@/shared/lib/cacheProvenance"
import { ProviderBadge } from "@/shared/ui/ProviderBadge"
import { documentSizeText } from "../model/documentSize"

export interface FetchResultProps {
  result: FetchResponse
  copied: boolean
  onCopy: (markdown: string) => void
}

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

/** Fetch result: document facts beside the parsed markdown document. */
export function FetchResult({ result: activeFetch, copied, onCopy }: FetchResultProps) {
  const cache = activeFetch.cache
  const isCached = cache?.cached === true
  // The wire name holds the raw provider value ("you"). The catalog name is the
  // display name, and `providerIdentity` resolves the alias plus the logo key.
  const provider = providerIdentity(activeFetch.document.providerId)
  return (
    <div className="grid grid-cols-1 lg:grid-cols-12 gap-6 xl:gap-8 items-start pt-2">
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
            <a
              href={activeFetch.document.url}
              target="_blank"
              rel="noreferrer"
              className="fs-link mono block text-[12px] break-all"
            >
              {activeFetch.document.url}
            </a>
          </div>

          {cache && factRow("Source", <CacheTierBadge variant="value" tier={cache.tier} bypassReason={cache.bypassReason} />)}
          {factRow(
            isCached ? "Originally from" : "Provider",
            <ProviderBadge
              providerId={provider.id}
              name={provider.name}
              className="text-[var(--text)]"
              logoClassName="size-3.5"
            />
          )}
          {cache ? cacheDetailRows(cache) : null}
          {factRow(
            "Content length",
            <span className="text-[var(--text)] tnum">
              {documentSizeText(new TextEncoder().encode(activeFetch.document.content).length)}
            </span>
          )}
          {factRow(
            "Latency",
            <span className={`tnum ${isCached ? "font-medium text-[var(--accent-seafoam)]" : "text-[var(--text)]"}`}>{formatLatency(activeFetch.executionTimeMs)}</span>,
            true
          )}
        </div>
      </div>

      <div className="lg:col-span-7 xl:col-span-8 min-w-0 p-5 rounded-lg border border-[var(--border-subtle)] bg-[var(--elevated)] space-y-3">
        <div className="flex items-center justify-between pb-3 border-b border-[var(--border-subtle)]">
          <span className="text-[13px] font-medium text-[var(--text-strong)]">Parsed markdown</span>
          <Button
            type="button"
            variant="outline"
            size="form"
            onClick={() => onCopy(activeFetch.document.markdown)}
          >
            {copied ? "Copied" : "Copy markdown"}
          </Button>
        </div>

        <pre className="p-4 rounded-md bg-[var(--surface)] border border-[var(--border-subtle)] text-[13px] text-[var(--text)] whitespace-pre-wrap [overflow-wrap:anywhere] leading-relaxed max-h-[600px] overflow-auto">
          {activeFetch.document.markdown}
        </pre>
      </div>
    </div>
  )
}
