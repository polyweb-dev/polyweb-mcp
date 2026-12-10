/**
 * Domain types for Polyweb's tiered caching engine, per-item provenance,
 * hit-rate telemetry, Qdrant/model infrastructure config, and SystemOne classification.
 */

export type CacheHitTier =
  | "exact"
  | "semantic"
  | "bm25"
  | "hybrid"
  | "url"
  | "stale_while_revalidate"
  | "miss"
  | "bypass"

export type CacheVolatilityTier = "realtime" | "dynamic" | "semi_static" | "evergreen"

export type CacheScope = "project" | "project_private_write" | "account"

export type CacheBackendKind = "sqlite" | "qdrant"

export type CacheRetrievalMode = "exact_only" | "bm25" | "dense" | "hybrid"

export type EmbeddingBackendKind = "none" | "openai_compat" | "tei" | "fastembed"

export type RerankBackendKind = "none" | "http" | "local"

export type RerankProtocolKind = "tei" | "cohere_v2" | "openai_compat"

export type ClassifierBackendKind = "heuristic" | "systemone_mock" | "systemone_http"

export type CacheTestTarget = "embedding" | "rerank" | "vector_store" | "classifier"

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
  estimatedSavingsUsd: number
}

export interface HotQueryStat {
  queryPreview: string
  operation: string
  provider: string
  category: CacheVolatilityTier
  hitCount: number
  ageSeconds: number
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
  qdrantGrpcPort: number
  qdrantPreferGrpc: boolean
  qdrantCollection: string
  qdrantCredentialId: string | null
  retrievalMode: CacheRetrievalMode
  embeddingBackend: EmbeddingBackendKind
  embeddingBaseUrl: string | null
  embeddingModel: string | null
  embeddingDimensions: number
  embeddingCredentialId: string | null
  rerankBackend: RerankBackendKind
  rerankProtocol: RerankProtocolKind
  rerankBaseUrl: string | null
  rerankModel: string | null
  rerankCredentialId: string | null
  classifierBackend: ClassifierBackendKind
  classifierBaseUrl: string | null
  classifierModel: string | null
  classifierCredentialId: string | null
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
  rerankProtocol?: RerankProtocolKind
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
  staleAfterSeconds: number
  confidence: number
  source: ClassifierBackendKind
  reason: string
  cacheable: boolean
}
