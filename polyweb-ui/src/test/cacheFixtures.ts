/** `/api/v1/system/cache/config` wire fixture shared by the Models page and the Storage cache policy tests. */
import type { CacheSystemConfigResponse, SystemCacheConfig } from "@/domains/cache"

export function systemCacheConfigFixture(overrides?: Partial<CacheSystemConfigResponse>, config?: Partial<SystemCacheConfig>): CacheSystemConfigResponse {
  return {
    revision: 1,
    config: {
      backend: "qdrant", qdrant_url: "http://qdrant:6333", qdrant_collection: "polyweb_semantic_cache", retrieval_mode: "hybrid",
      embedding_backend: "tei", embedding_base_url: "http://tei-embed:8080", embedding_model: "jinaai/jina-embeddings-v2-small-en", embedding_dimensions: 512,
      rerank_backend: "tei", rerank_base_url: "http://tei-rerank:8081", rerank_model: "BAAI/bge-reranker-v2-m3",
      classifier_backend: "systemone_http", classifier_base_url: "https://openrouter.ai", classifier_model: "typesafe/jev-1.14",
      vault_revision: 1, lookup_timeout_ms: 500, max_cache_bytes: 536_870_912, max_entries: 50_000, cleanup_interval_seconds: 300,
      ...config,
    },
    embedding_fingerprint: "jina:512",
    effective_qdrant_collection: null,
    secrets: { qdrant_configured: true, embedding_configured: true, rerank_configured: true, classifier_configured: true },
    namespace_reset_notice: false,
    allow_private_endpoints: false,
    ...overrides,
  }
}
