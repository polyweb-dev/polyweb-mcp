import type { SearchResult } from "@/domains/execution"
import type { ResponseCacheInfo } from "@/shared/lib/cacheProvenance"
import { SearchResultInspector } from "@/shared/ui/SearchResultInspector"
import { extractSafeMetadataFacts } from "../model/scrapecreatorsCatalog"
import { toPlaygroundResultView } from "../model/searchResultPresentation"

const IGNORED_META_KEYS = new Set(["sources", "score", "title", "url", "snippet", "raw"])

/** Live result inspector: adapts to the shared inspector and surfaces safe normalized fields. */
export function ResultInspector({ result, responseCache, mixedSources }: { result: SearchResult | null; responseCache?: ResponseCacheInfo; mixedSources?: boolean }) {
  const facts = result ? extractSafeMetadataFacts(result.rawMetadata, IGNORED_META_KEYS) : []
  return (
    <div className="min-w-0 space-y-3">
      <SearchResultInspector result={result === null ? null : toPlaygroundResultView(result, true, { responseCache, mixedSources })} />
      {facts.length > 0 && (
        <div className="min-w-0 rounded-lg border border-[var(--border-subtle)] bg-[var(--elevated)] p-4 space-y-2">
          <span className="block text-[12px] font-medium text-[var(--text-strong)]">Normalized fields</span>
          <dl className="grid min-w-0 grid-cols-2 gap-x-3 gap-y-2 text-[12px]">
            {facts.map(([label, val]) => (
              <div key={label} className="min-w-0">
                <dt className="text-[11px] text-[var(--muted)]">{label}</dt>
                <dd className="min-w-0 text-[var(--text-strong)] tnum [overflow-wrap:anywhere]">{val}</dd>
              </div>
            ))}
          </dl>
        </div>
      )}
    </div>
  )
}
