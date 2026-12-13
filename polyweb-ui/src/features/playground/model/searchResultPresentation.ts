import type { SearchResult } from "@/domains/execution"
import { providerIdentity } from "@/domains/providers"
import { formatDate } from "@/shared/lib/formatTime"
import { formatCacheAge, formatCacheDuration, formatVolatilityLabel, type ItemCacheInfo, type ResponseCacheInfo } from "@/shared/lib/cacheProvenance"
import type { ResultCacheView, ResultProviderView, SearchResultView } from "@/shared/ui/searchResultView"

const SINGLE_CONTRIBUTOR = 1

function plainSnippet(snippet: string): string {
  return snippet
    .replace(/^[ \t]*\|?[ \t:|-]*---[ \t:|-]*\|?[ \t]*$/gm, "")
    .replace(/^[ \t]*\|.*$/gm, (row) => row
      .replace(/^[ \t]*\|[ \t]*|[ \t]*\|[ \t]*$/g, "")
      .replace(/^Description[ \t]*\|[ \t]*/i, "")
      .replace(/(?<!\\)[ \t]*\|[ \t]*/g, " "))
    .replace(/\\\|/g, "|")
    .replace(/!?\[([^\]]+)\]\([^)]+\)/g, "$1")
    .replace(/^\s{0,3}(?:#{1,6}\s+|[-*+]\s+|>\s*)/gm, "")
    .replace(/(\*\*|__|~~|`)(.*?)\1/g, "$2")
    .replace(/(^|[\s(])\*([^*\n]+)\*/g, "$1$2")
    .replace(/^\s*Description\s+(?=English\s*:)/i, "")
}

/**
 * Contributor ids of one hit in recorded order, deduplicated without a sort.
 * A multi-source hit lists every recorded engine; a single-source hit keeps the
 * provider the execution mapped for it.
 */
function contributorsOf(result: SearchResult): ResultProviderView[] {
  const recorded =
    result.sources !== undefined && result.sources.length > SINGLE_CONTRIBUTOR
      ? result.sources
      : [result.providerId]
  const seen = new Set<string>()
  const contributors: ResultProviderView[] = []
  for (const raw of recorded) {
    const identity = providerIdentity(raw)
    if (identity.id === "" || seen.has(identity.id)) continue
    seen.add(identity.id)
    contributors.push(identity)
  }
  return contributors
}

const ageText = (m: ItemCacheInfo, uniform?: ResponseCacheInfo): string | undefined => {
  if (uniform !== undefined && m.ageSeconds === uniform.ageSeconds && m.cachedAt === uniform.cachedAt) return undefined
  return m.ageSeconds !== undefined || m.cachedAt !== undefined ? formatCacheAge(m.ageSeconds, m.cachedAt) : undefined
}

function buildCachedView(m: ItemCacheInfo, uniform?: ResponseCacheInfo): ResultCacheView {
  const tier = m.tier ?? "exact"
  return {
    cached: true,
    tier,
    omitSource: uniform !== undefined && tier === uniform.tier,
    ageLabel: ageText(m, uniform),
    ttlRemainingLabel: m.ttlRemainingSeconds !== undefined ? formatCacheDuration(m.ttlRemainingSeconds) : undefined,
    categoryLabel: m.category !== undefined ? formatVolatilityLabel(m.category) : undefined,
    similarity: m.similarity,
    matchedQuery: m.matchedQuery,
    cachedAt: m.cachedAt,
  }
}

const cachedFallback = (context?: { responseCache?: ResponseCacheInfo; mixedSources?: boolean }): ResponseCacheInfo | undefined =>
  context && !context.mixedSources && context.responseCache?.cached ? context.responseCache : undefined

function toResultCacheView(itemCache: ItemCacheInfo | undefined, context?: { responseCache?: ResponseCacheInfo; mixedSources?: boolean }): ResultCacheView | undefined {
  const fallback = cachedFallback(context)
  if (itemCache ? itemCache.cached : fallback) return buildCachedView({ ...fallback, ...itemCache, cached: true }, fallback)
  if (!context?.mixedSources) return undefined
  return { cached: false, tier: itemCache?.tier ?? "miss" }
}

/**
 * Playground adapter: one execution result in the shared presentation. The
 * match score stays a percentage and the recorded published date is kept.
 */
export function toPlaygroundResultView(result: SearchResult, showAttribution = true, cacheContext?: { responseCache?: ResponseCacheInfo; mixedSources?: boolean }): SearchResultView {
  const cache = toResultCacheView(result.cache, cacheContext)
  return {
    id: result.id,
    title: result.title,
    url: result.url,
    snippet: plainSnippet(result.snippet),
    providers: showAttribution ? contributorsOf(result) : [],
    attributionLabel: cache?.cached ? "Originally from" : "Provider",
    score: { label: "Score", value: result.relevanceScore, format: "percent" },
    ...(result.publishedDate !== undefined ? {
      publishedDate: formatDate(/^\d{4}-\d{2}-\d{2}$/.test(result.publishedDate) ? `${result.publishedDate}T00:00:00` : result.publishedDate),
    } : {}),
    ...(cache !== undefined ? { cache } : {}),
  }
}
