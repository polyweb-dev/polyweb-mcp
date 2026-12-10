/**
 * Domain types for Polyweb's tiered caching engine, per-item provenance,
 * hit-rate telemetry, Qdrant/model infrastructure config, and SystemOne classification.
 */

export const CACHE_HIT_TIERS = [
  "exact",
  "semantic",
  "bm25",
  "hybrid",
  "url",
  "miss",
  "bypass",
] as const
export type CacheHitTier = (typeof CACHE_HIT_TIERS)[number]

export const CACHE_VOLATILITY_TIERS = [
  "realtime",
  "dynamic",
  "semi_static",
  "evergreen",
] as const
export type CacheVolatilityTier = (typeof CACHE_VOLATILITY_TIERS)[number]

export type CacheScope = "project" | "project_private_write" | "account"

export const CACHE_BACKENDS = ["sqlite", "qdrant"] as const
export type CacheBackendKind = (typeof CACHE_BACKENDS)[number]

export const CACHE_RETRIEVAL_MODES = ["exact_only", "bm25", "dense", "hybrid"] as const
export type CacheRetrievalMode = (typeof CACHE_RETRIEVAL_MODES)[number]

export const EMBEDDING_BACKENDS = ["none", "openai_compat", "tei", "fastembed"] as const
export type EmbeddingBackendKind = (typeof EMBEDDING_BACKENDS)[number]

export const RERANK_BACKENDS = ["none", "tei", "cohere_v2"] as const
export type RerankBackendKind = (typeof RERANK_BACKENDS)[number]

export const CLASSIFIER_BACKENDS = ["heuristic", "systemone_mock", "systemone_http"] as const
export type ClassifierBackendKind = (typeof CLASSIFIER_BACKENDS)[number]

export const CACHE_TEST_TARGETS = ["embedding", "rerank", "vector_store", "classifier"] as const
export type CacheTestTarget = (typeof CACHE_TEST_TARGETS)[number]

export interface ItemCacheInfo {
  cached: boolean
  tier?: CacheHitTier
  cachedAt?: string
  ageSeconds?: number
  category?: CacheVolatilityTier
  similarity?: number
  matchedQuery?: string
}

export interface ResponseCacheInfo {
  cached: boolean
  tier: CacheHitTier
  cachedAt?: string
  ageSeconds?: number
  ttlSeconds?: number
  category?: CacheVolatilityTier
  similarity?: number
  matchedQuery?: string
  cachedItemCount: number
  liveItemCount: number
  estimatedSavingsUsd?: number
  bypassReason?: string
  etag?: string
  modelInferenceMs?: number
}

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
  exactHits: number
  semanticHits: number
  bm25Hits: number
  hybridHits: number
  urlHits: number
  misses: number
  bypasses: number
  savingsUsd: number
}

export interface HotQueryStat {
  queryPreview: string
  operation: string
  provider: string
  category: CacheVolatilityTier
  hitCount: number
  lastAccessedAt: string
  estimatedSavingsUsd: number
  pinned: boolean
}

export interface CacheMetricsSnapshot {
  windowHours: number
  totalLookups: number
  totalHits: number
  totalMisses: number
  totalBypasses: number
  hitRate: number
  hitsByTier: Record<string, number>
  bypassesByReason: Record<string, number>
  estimatedSavingsUsd: number
  quotaCallsAvoided: number
  avgHitLatencyMs: number
  avgMissLatencyMs: number
  avgPassthroughMs: number
  speedupFactor: number | null
  storageEntries: number
  storageBytes: number
  maxCacheBytes: number
  maxEntries: number
  headHitShare: number
  oneHitTailRatio: number
  categories: CacheCategoryStats[]
  timeline: CacheTimeBucket[]
  hotQueries: HotQueryStat[]
  activeBackend: CacheBackendKind
  activeRetrievalMode: CacheRetrievalMode
  embeddingFingerprint: string | null
  generatedAt: string
}

export interface CacheEntrySummary {
  entryId: string
  kind: "search" | "fetch"
  scope: string
  provider: string
  label: string
  category: CacheVolatilityTier
  subCategory: string | null
  pinned: boolean
  hitCount: number
  payloadBytes: number
  createdAt: string
  expiresAt: string
  lastAccessedAt: string
  ageSeconds: number
}

export interface CacheEntriesResponse {
  items: CacheEntrySummary[]
  total: number
}

export interface CacheCleanupResult {
  expiredRemoved: number
  evictedRemoved: number
  purgedRemoved: number
  vectorRemoved: number
  freedBytes: number
  remainingEntries: number
  remainingBytes: number
  ranAt: string
}

export interface SystemCacheConfig {
  backend: CacheBackendKind
  qdrantUrl: string | null
  qdrantCollection: string
  retrievalMode: CacheRetrievalMode
  embeddingBackend: EmbeddingBackendKind
  embeddingBaseUrl: string | null
  embeddingModel: string | null
  embeddingDimensions: number
  rerankBackend: RerankBackendKind
  rerankBaseUrl: string | null
  rerankModel: string | null
  classifierBackend: ClassifierBackendKind
  classifierBaseUrl: string | null
  classifierModel: string | null
  vaultRevision: number
  lookupTimeoutMs: number
  maxCacheBytes: number
  maxEntries: number
  cleanupIntervalSeconds: number
}

export interface CacheSecretSlotsStatus {
  qdrantConfigured: boolean
  embeddingConfigured: boolean
  rerankConfigured: boolean
  classifierConfigured: boolean
}

export interface CacheSystemConfigResponse {
  revision: number
  config: SystemCacheConfig
  embeddingFingerprint: string | null
  secrets: CacheSecretSlotsStatus
  namespaceResetNotice: boolean
}

export interface CacheSystemConfigUpdate {
  expectedRevision: number
  config: SystemCacheConfig
  qdrantApiKey?: string
  clearQdrantApiKey?: boolean
  embeddingApiKey?: string
  clearEmbeddingApiKey?: boolean
  rerankApiKey?: string
  clearRerankApiKey?: boolean
  classifierApiKey?: string
  clearClassifierApiKey?: boolean
}

export interface CacheConnectionTestRequest {
  target: CacheTestTarget
  backend?: CacheBackendKind
  qdrantUrl?: string | null
  qdrantCollection?: string
  qdrantApiKey?: string
  embeddingBackend?: EmbeddingBackendKind
  embeddingBaseUrl?: string | null
  embeddingModel?: string | null
  embeddingDimensions?: number
  embeddingApiKey?: string
  rerankBackend?: RerankBackendKind
  rerankBaseUrl?: string | null
  rerankModel?: string | null
  rerankApiKey?: string
  classifierBackend?: ClassifierBackendKind
  classifierBaseUrl?: string | null
  classifierModel?: string | null
  classifierApiKey?: string
}

export interface CacheConnectionTestResult {
  target: CacheTestTarget
  ok: boolean
  latencyMs: number
  detail: string
  detectedDimensions: number | null
  configuredDimensions: number | null
  dimensionMismatch: boolean
  testedAt: string
}

export interface ClassificationResult {
  category: CacheVolatilityTier
  subCategory: string
  recommendedTtlSeconds: number
  confidence: number
  source: ClassifierBackendKind
  reason: string
  cacheable: boolean
}
