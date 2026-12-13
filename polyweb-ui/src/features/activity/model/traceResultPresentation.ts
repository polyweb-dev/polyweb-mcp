import type { TraceSearchResult } from "@/domains/activity"
import { providerIdentity, type ProviderIdentity } from "@/domains/providers"
import { formatCacheAge, isCacheHitTier, type CacheHitTier, type CacheVolatilityTier } from "@/shared/lib/cacheProvenance"
import type { ResultCacheView, SearchResultView } from "@/shared/ui/searchResultView"

export interface TraceCacheContext {
  tier?: CacheHitTier
  ageSeconds?: number
  cachedAt?: string
  category?: CacheVolatilityTier
  mixedSources?: boolean
}

export interface TraceResultViewOptions {
  result: TraceSearchResult
  rank: number
  total: number
  mode: "fusion" | "provider"
  providerId: string | null
  traceCache?: TraceCacheContext
}

const ATTRIBUTION_LABELS = {
  fusion: "Contributing providers",
  provider: "Provider",
} as const

const SCORE_LABELS = {
  fusion: "Fusion score",
  provider: "Provider score",
} as const

const CONTRIBUTOR_SEPARATOR = ","

/** Remove common Markdown formatting from a plain-text result excerpt. */
export function plainTraceSnippet(snippet: string): string {
  return snippet
    .replace(/!?\[([^\]]+)\]\([^)]+\)/g, "$1")
    .replace(/^\s{0,3}[-*+]\s+/gm, "")
    .replace(/(\*\*|__|~~|`)(.*?)\1/g, "$2")
    .replace(/(^|[\s(])\*([^*\n]+)\*/g, "$1$2")
}

/**
 * Contributor ids of a fused result. The fusion projection stores them as one
 * comma-separated `source` text, so this adapter trims, normalizes, and
 * deduplicates that text in its recorded order without a sort.
 */
function contributorIdentities(source: string | null): ProviderIdentity[] {
  if (source === null) return []
  const seen = new Set<string>()
  const contributors: ProviderIdentity[] = []
  for (const part of source.split(CONTRIBUTOR_SEPARATOR)) {
    const identity = providerIdentity(part)
    if (identity.id === "" || seen.has(identity.id)) continue
    seen.add(identity.id)
    contributors.push(identity)
  }
  return contributors
}

/** A single-provider result keeps the identity its scope recorded. */
function scopedIdentities(providerId: string | null): ProviderIdentity[] {
  if (providerId === null) return []
  const identity = providerIdentity(providerId)
  return identity.id === "" ? [] : [identity]
}

function itemAgeLabel(result: TraceSearchResult, uniform?: TraceCacheContext): string | undefined {
  if (uniform !== undefined && result.cacheAgeSeconds === uniform.ageSeconds && result.cachedAt === uniform.cachedAt) return undefined
  return result.cacheAgeSeconds !== undefined || result.cachedAt !== undefined ? formatCacheAge(result.cacheAgeSeconds, result.cachedAt) : undefined
}

function cachedItemView(result: TraceSearchResult, uniform?: TraceCacheContext): ResultCacheView {
  const tier = result.cacheTier ?? uniform?.tier ?? "exact"
  return {
    cached: true,
    tier,
    omitSource: uniform !== undefined && tier === uniform.tier,
    ageLabel: itemAgeLabel(result, uniform),
    cachedAt: result.cachedAt,
  }
}

function traceResultCacheView(result: TraceSearchResult, traceCache?: TraceCacheContext): ResultCacheView | undefined {
  const uniform = traceCache && !traceCache.mixedSources && isCacheHitTier(traceCache.tier) ? traceCache : undefined
  if (result.cached === true || (result.cached === undefined && uniform !== undefined)) {
    return cachedItemView(result, uniform)
  }
  return traceCache?.mixedSources ? { cached: false, tier: result.cacheTier ?? "miss" } : undefined
}

/**
 * Activity adapter: one recorded trace result in the shared presentation. The
 * rank and the recorded order are the identity, never the URL. A missing score
 * stays missing and a missing contributor list stays empty.
 */
export function toTraceResultView(options: TraceResultViewOptions): SearchResultView {
  const { result, rank, total, mode, providerId, traceCache } = options
  const cache = traceResultCacheView(result, traceCache)
  return {
    id: String(rank),
    title: result.title,
    url: result.url,
    snippet: result.snippet,
    providers:
      mode === "fusion" ? contributorIdentities(result.source) : scopedIdentities(providerId),
    attributionLabel: cache?.cached ? "Originally from" : ATTRIBUTION_LABELS[mode],
    score: { label: SCORE_LABELS[mode], value: result.score, format: "decimal" },
    rank,
    total,
    ...(cache !== undefined ? { cache } : {}),
  }
}
