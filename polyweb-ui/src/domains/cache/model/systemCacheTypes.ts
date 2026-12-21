/** Wire contracts for `/api/v1/system/cache/config` infrastructure administration. */
import type { CacheVolatilityTier } from "@/shared/lib/cacheProvenance"

export const CACHE_BACKENDS = ["sqlite", "qdrant"] as const
export type CacheBackendKind = (typeof CACHE_BACKENDS)[number]
export const CACHE_RETRIEVAL_MODES = ["exact_only", "dense", "bm25", "hybrid"] as const
export type CacheRetrievalMode = (typeof CACHE_RETRIEVAL_MODES)[number]
export const EMBEDDING_BACKENDS = ["none", "openai_compat", "tei", "fastembed"] as const
export type EmbeddingBackendKind = (typeof EMBEDDING_BACKENDS)[number]
export const RERANK_BACKENDS = ["none", "openai_compat", "tei", "cohere_v2"] as const
export type RerankBackendKind = (typeof RERANK_BACKENDS)[number]
export const CLASSIFIER_BACKENDS = ["heuristic", "systemone_mock", "systemone_http", "gemini"] as const
export type ClassifierBackendKind = (typeof CLASSIFIER_BACKENDS)[number]
export const CACHE_VAULT_SLOTS = ["qdrant", "embedding", "rerank", "classifier"] as const
export type CacheVaultSlot = (typeof CACHE_VAULT_SLOTS)[number]
export const CACHE_TEST_TARGETS = ["embedding", "rerank", "vector_store", "classifier"] as const
export type CacheTestTarget = (typeof CACHE_TEST_TARGETS)[number]
export const CACHE_VOLATILITY_TIERS = ["realtime", "dynamic", "semi_static", "evergreen"] as const

export type CacheSecretSlotsStatus = Record<`${CacheVaultSlot}_configured`, boolean>
export type CacheApiKeyFields = Partial<Record<`${CacheVaultSlot}_api_key`, string>>
export type CacheClearKeyFields = Record<`clear_${CacheVaultSlot}_api_key`, boolean>

export interface SystemCacheConfig {
  backend: CacheBackendKind; qdrant_url: string | null; qdrant_collection: string; retrieval_mode: CacheRetrievalMode
  embedding_backend: EmbeddingBackendKind; embedding_base_url: string | null; embedding_model: string | null; embedding_dimensions: number
  rerank_backend: RerankBackendKind; rerank_base_url: string | null; rerank_model: string | null
  classifier_backend: ClassifierBackendKind; classifier_base_url: string | null; classifier_model: string | null
  vault_revision: number; lookup_timeout_ms: number; max_cache_bytes: number; max_entries: number; cleanup_interval_seconds: number
}

export interface CacheSystemConfigResponse {
  revision: number; config: SystemCacheConfig; embedding_fingerprint: string | null
  /** Qdrant collection actually in use: the configured name suffixed with the embedding fingerprint. */
  effective_qdrant_collection: string | null
  secrets: CacheSecretSlotsStatus; namespace_reset_notice: boolean
  /** Whether the server allows private/loopback outbound endpoints (`POLYWEB_ALLOW_PRIVATE_ENDPOINTS`). */
  allow_private_endpoints: boolean
}

export type CacheSystemConfigUpdate = { expected_revision: number; config: SystemCacheConfig } & CacheApiKeyFields & CacheClearKeyFields

export interface CacheConnectionTestRequest extends CacheApiKeyFields {
  target: CacheTestTarget; backend?: CacheBackendKind | null; qdrant_url?: string | null; qdrant_collection?: string | null
  embedding_backend?: EmbeddingBackendKind | null; embedding_base_url?: string | null; embedding_model?: string | null; embedding_dimensions?: number | null
  rerank_backend?: RerankBackendKind | null; rerank_base_url?: string | null; rerank_model?: string | null
  classifier_backend?: ClassifierBackendKind | null; classifier_base_url?: string | null; classifier_model?: string | null
}
/** One live connection probe: in flight, answered by the server, or failed before an answer. */
export type CacheProbeState = { status: "testing" } | { status: "done"; result: CacheConnectionTestResponse } | { status: "error"; message: string }
export interface CacheConnectionTestResponse { target: CacheTestTarget; ok: boolean; latency_ms: number; detail: string; detected_dimensions: number | null; configured_dimensions: number | null; dimension_mismatch: boolean; tested_at: string }
export interface CacheClassifyRequest { query: string; backend?: ClassifierBackendKind | null; operation?: "search" | "fetch" }
export interface CacheClassifyResponse {
  category: CacheVolatilityTier; sub_category: string | null; recommended_ttl_seconds: number; confidence: number
  source: ClassifierBackendKind; reason: string; cacheable: boolean; inference_ms: number | null; cacheable_score: number | null; model: string | null
}
export interface CacheCleanupResult { expired_removed: number; evicted_removed: number; purged_removed: number; vector_removed: number; freed_bytes: number; remaining_entries: number; remaining_bytes: number; ran_at: string }
