/** Domain contracts and operator-English formatters for project cache analytics. */
import type { CacheVolatilityTier } from "@/shared/lib/cacheProvenance"

export type { CacheVolatilityTier }
export const CACHE_VOLATILITY_TIERS = ["realtime", "dynamic", "semi_static", "evergreen"] as const
export const CACHE_BACKENDS = ["sqlite", "qdrant"] as const
export const CACHE_RETRIEVAL_MODES = ["exact_only", "bm25", "dense", "hybrid"] as const
export const CACHE_SCOPES = ["account", "project", "project_private_write"] as const
export type CacheBackendKind = (typeof CACHE_BACKENDS)[number]
export type CacheRetrievalMode = (typeof CACHE_RETRIEVAL_MODES)[number]
export type CacheScope = (typeof CACHE_SCOPES)[number]

export interface CacheCategoryStats {
  category: CacheVolatilityTier
  entries: number
  pinnedEntries: number
  payloadBytes: number
  hits: number
  misses: number
  hitRate: number
  avgTtlSeconds: number
}

export interface CacheTimeBucket {
  bucketStart: string
  hits: number
  upstreamHits?: number
  misses: number
  savingsUsd: number
  localSavingsUsd?: number
  upstreamSavingsUsd?: number
  unpricedHits?: number
}

export interface CacheMetricsSnapshot {
  totalLookups: number
  totalHits: number
  totalMisses: number
  totalBypasses: number
  hitRate: number
  hitsByTier: Record<string, number>
  localHits?: number
  upstreamHits?: number
  estimatedSavingsUsd: number
  localSavingsUsd?: number
  upstreamSavingsUsd?: number
  unpricedHits?: number
  quotaCallsAvoided: number
  avgHitLatencyMs: number
  avgLocalHitLatencyMs?: number
  avgUpstreamHitLatencyMs?: number
  avgMissLatencyMs: number
  speedupFactor: number | null
  storageEntries: number
  storageBytes: number
  maxCacheBytes: number
  headHitShare: number
  oneHitTailRatio: number
  categories: CacheCategoryStats[]
  timeline: CacheTimeBucket[]
  activeBackend: CacheBackendKind
  activeRetrievalMode: CacheRetrievalMode
  activeScope: CacheScope
}

const RETRIEVAL_MODES: Record<CacheRetrievalMode, string> = { exact_only: "Exact only", dense: "Dense", bm25: "Keyword", hybrid: "Hybrid" }
const CATEGORY_HINTS: Record<CacheVolatilityTier, string> = {
  evergreen: "Docs, specs, and reference answers", semi_static: "Guides, comparisons, and benchmarks",
  dynamic: "Release notes and recent updates", realtime: "Live prices, scores, and weather",
}

export function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return "0 B"
  if (bytes < 1024) return `${Math.round(bytes)} B`
  if (bytes < 1_048_576) return `${(bytes / 1024).toFixed(1)} KB`
  if (bytes < 1_073_741_824) return `${(bytes / 1_048_576).toFixed(1)} MB`
  return `${(bytes / 1_073_741_824).toFixed(2)} GB`
}
export const formatPercent = (ratio: number, decimals = 1): string =>
  `${((Number.isFinite(ratio) ? Math.max(0, Math.min(1, ratio)) : 0) * 100).toFixed(decimals)}%`
export const formatBackendLabel = (b: CacheBackendKind): string => (b === "qdrant" ? "Qdrant" : "SQLite")
export const formatRetrievalModeLabel = (m: CacheRetrievalMode): string => RETRIEVAL_MODES[m]
export const categoryHint = (c: CacheVolatilityTier): string => CATEGORY_HINTS[c]
