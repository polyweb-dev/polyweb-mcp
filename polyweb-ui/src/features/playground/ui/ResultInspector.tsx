import type { SearchResult } from "@/domains/execution"
import type { ResponseCacheInfo } from "@/shared/lib/cacheProvenance"
import { SearchResultInspector } from "@/shared/ui/SearchResultInspector"
import { toPlaygroundResultView } from "../model/searchResultPresentation"

/** Live result inspector: a thin adapter to the shared inspector. */
export function ResultInspector({ result, responseCache, mixedSources }: { result: SearchResult | null; responseCache?: ResponseCacheInfo; mixedSources?: boolean }) {
  return (
    <SearchResultInspector result={result === null ? null : toPlaygroundResultView(result, true, { responseCache, mixedSources })} />
  )
}
