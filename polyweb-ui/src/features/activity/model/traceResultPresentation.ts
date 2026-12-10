import type { TraceSearchResult } from "@/domains/activity"
import { cacheTierTone, formatCacheAge, formatCacheTierShort } from "@/domains/cache"
import { providerIdentity, type ProviderIdentity } from "@/domains/providers"
import type { ResultCacheView, SearchResultView } from "@/shared/ui/searchResultView"

export interface TraceResultViewOptions {
  result: TraceSearchResult
  rank: number
  total: number
  mode: "fusion" | "provider"
  providerId: string | null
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

function traceResultCacheView(result: TraceSearchResult): ResultCacheView | undefined {
  if (result.cached === undefined) return undefined
  if (!result.cached) {
    return { cached: false, label: "Live", tone: "neutral", title: "Fetched live from provider" }
  }
  const tierShort = result.cacheTier ? formatCacheTierShort(result.cacheTier) : "Cache"
  const hasAge = result.cacheAgeSeconds != null || result.cachedAt != null
  const ageLabel = hasAge ? formatCacheAge(result.cacheAgeSeconds, result.cachedAt) : undefined
  return {
    cached: true,
    label: `Cached · ${tierShort}`,
    tone: cacheTierTone(result.cacheTier),
    title: ageLabel ? `Served from ${tierShort} cache (${ageLabel})` : `Served from ${tierShort} cache`,
    ...(ageLabel !== undefined ? { ageLabel } : {}),
    ...(result.cachedAt ? { cachedAt: result.cachedAt } : {}),
  }
}

/**
 * Activity adapter: one recorded trace result in the shared presentation. The
 * rank and the recorded order are the identity, never the URL. A missing score
 * stays missing and a missing contributor list stays empty.
 */
export function toTraceResultView(options: TraceResultViewOptions): SearchResultView {
  const { result, rank, total, mode, providerId } = options
  const cache = traceResultCacheView(result)
  return {
    id: String(rank),
    title: result.title,
    url: result.url,
    snippet: result.snippet,
    providers:
      mode === "fusion" ? contributorIdentities(result.source) : scopedIdentities(providerId),
    attributionLabel: ATTRIBUTION_LABELS[mode],
    score: { label: SCORE_LABELS[mode], value: result.score, format: "decimal" },
    rank,
    total,
    ...(cache !== undefined ? { cache } : {}),
  }
}
