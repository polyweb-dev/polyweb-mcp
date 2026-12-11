import { afterEach, describe, expect, it, vi } from "vitest"
import { installFetchStub, ok } from "@/test/fetchMock"
import {
  classifyQuerySystemOne,
  cleanupProjectCache,
  decodeCacheMetrics,
  decodeSystemConfigResponse,
  deleteProjectCacheEntry,
  getProjectCacheMetrics,
  getSystemCacheConfig,
  listProjectCacheEntries,
  pinProjectCacheEntry,
  purgeProjectCache,
  testCacheConnection,
  updateSystemCacheConfig,
} from "./cacheApi"

afterEach(() => vi.unstubAllGlobals())

/** Matches exact Pydantic JSON serialization (including Decimal-as-string & exact keys). */
const SAMPLE_METRICS_WIRE = {
  window_hours: 24,
  total_lookups: 120,
  total_hits: 72,
  total_misses: 40,
  total_bypasses: 8,
  hit_rate: 0.6,
  hits_by_tier: { exact: 40, hybrid: 22, url: 10 },
  bypasses_by_reason: { realtime_query: 8 },
  estimated_savings_usd: "0.3600",
  quota_calls_avoided: 72,
  avg_hit_latency_ms: 4.5,
  avg_miss_latency_ms: 420.0,
  avg_passthrough_ms: 6.2,
  speedup_factor: 67.7,
  storage_entries: 45,
  storage_bytes: 524288,
  max_cache_bytes: 536870912,
  max_entries: 50000,
  head_hit_share: 0.72,
  one_hit_tail_ratio: 0.28,
  categories: [
    {
      category: "evergreen",
      entries: 30,
      pinned_entries: 2,
      payload_bytes: 300000,
      hits: 55,
      misses: 10,
      hit_rate: 0.846,
      avg_ttl_seconds: 86400,
    },
  ],
  timeline: [
    {
      bucket_start: "2026-12-10T01:00:00Z",
      exact_hits: 10,
      semantic_hits: 2,
      bm25_hits: 1,
      hybrid_hits: 4,
      url_hits: 3,
      misses: 8,
      bypasses: 1,
      savings_usd: "0.1050",
    },
  ],
  hot_queries: [
    {
      label: "python asyncio gather",
      kind: "search",
      provider: "tavily",
      category: "evergreen",
      hit_count: 14,
      last_accessed_at: "2026-12-10T01:55:00Z",
      estimated_savings_usd: "0.0700",
      pinned: true,
    },
  ],
  active_backend: "qdrant",
  active_retrieval_mode: "hybrid",
  embedding_fingerprint: "tei:jina-v2-small:512",
  generated_at: "2026-12-10T02:00:00Z",
}

const SAMPLE_SYSTEM_CONFIG_WIRE = {
  revision: 3,
  config: {
    backend: "qdrant",
    qdrant_url: "http://qdrant:6333",
    qdrant_collection: "polyweb_semantic_cache",
    retrieval_mode: "hybrid",
    embedding_backend: "tei",
    embedding_base_url: "http://tei-embedder:8080",
    embedding_model: "jinaai/jina-embeddings-v2-small-en",
    embedding_dimensions: 512,
    rerank_backend: "tei",
    rerank_base_url: "http://tei-reranker:8080",
    rerank_model: "cross-encoder/ms-marco-MiniLM-L6-v2",
    classifier_backend: "systemone_mock",
    classifier_base_url: null,
    classifier_model: null,
    vault_revision: 1,
    lookup_timeout_ms: 500,
    max_cache_bytes: 536870912,
    max_entries: 50000,
    cleanup_interval_seconds: 300,
  },
  embedding_fingerprint: "tei:jinaai/jina-embeddings-v2-small-en:512",
  secrets: {
    qdrant_configured: true,
    embedding_configured: false,
    rerank_configured: false,
    classifier_configured: false,
  },
  namespace_reset_notice: false,
}

describe("cacheApi decoders and requests", () => {
  it("decodes Pydantic wire payloads including Decimal strings, savings_usd, and HotQueryStat", () => {
    const metrics = decodeCacheMetrics(SAMPLE_METRICS_WIRE)
    expect(metrics.totalHits).toBe(72)
    expect(metrics.hitRate).toBe(0.6)
    expect(metrics.estimatedSavingsUsd).toBeCloseTo(0.36)
    expect(metrics.headHitShare).toBe(0.72)
    expect(metrics.categories[0]?.pinnedEntries).toBe(2)
    expect(metrics.timeline[0]?.hybridHits).toBe(4)
    expect(metrics.timeline[0]?.savingsUsd).toBeCloseTo(0.105)
    expect(metrics.hotQueries[0]?.queryPreview).toBe("python asyncio gather")
    expect(metrics.hotQueries[0]?.operation).toBe("search")
    expect(metrics.hotQueries[0]?.lastAccessedAt).toBe("2026-12-10T01:55:00Z")
    expect(metrics.hotQueries[0]?.estimatedSavingsUsd).toBeCloseTo(0.07)
    expect(metrics.hotQueries[0]?.pinned).toBe(true)

    // Rows missing backend `label` (e.g. legacy `query_preview`) are dropped safely
    const dropped = decodeCacheMetrics({
      ...SAMPLE_METRICS_WIRE,
      hot_queries: [{ query_preview: "legacy wrong key", hit_count: 5 }],
    })
    expect(dropped.hotQueries).toEqual([])

    const cfg = decodeSystemConfigResponse(SAMPLE_SYSTEM_CONFIG_WIRE)
    expect(cfg.revision).toBe(3)
    expect(cfg.config.backend).toBe("qdrant")
    expect(cfg.config.rerankBackend).toBe("tei")
    expect(cfg.config.vaultRevision).toBe(1)
    expect(cfg.secrets.qdrantConfigured).toBe(true)
  })

  it("throws cleanly on null or malformed payloads instead of fabricating defaults", () => {
    expect(() => decodeCacheMetrics(null)).toThrow(/cache metrics/i)
    expect(() => decodeCacheMetrics({})).toThrow(/cache metrics/i)
    expect(() => decodeSystemConfigResponse(null)).toThrow(/system cache config/i)
    expect(() => decodeSystemConfigResponse({ revision: 1 })).toThrow(/system cache config/i)
  })

  it("calls project metrics, cleanup, purge, entry list/pin/delete endpoints", async () => {
    const stub = installFetchStub((req) => {
      if (req.url.includes("/cache/metrics")) return ok(SAMPLE_METRICS_WIRE)
      if (req.url.includes("/cache/entries/e-1")) return ok({ deleted: true, pinned: true })
      if (req.url.includes("/cache/entries")) {
        return ok({
          total: 1,
          items: [
            {
              entry_id: "e-1",
              kind: "search",
              scope: "project",
              provider: "tavily",
              label: "python asyncio",
              category: "evergreen",
              sub_category: "documentation",
              pinned: false,
              hit_count: 5,
              payload_bytes: 2048,
              created_at: "2026-12-10T01:00:00Z",
              expires_at: "2026-12-11T01:00:00Z",
              last_accessed_at: "2026-12-10T01:30:00Z",
              age_seconds: 1800,
            },
          ],
        })
      }
      return ok({
        expired_removed: 2,
        evicted_removed: 0,
        purged_removed: 1,
        vector_removed: 1,
        freed_bytes: 4096,
        remaining_entries: 10,
        remaining_bytes: 20480,
        ran_at: "2026-12-10T02:00:00Z",
      })
    })

    const m = await getProjectCacheMetrics("proj-1", 168)
    expect(m.activeBackend).toBe("qdrant")
    expect(stub.requests[0]?.url).toBe("/api/v1/projects/proj-1/cache/metrics?window_hours=168")

    const list = await listProjectCacheEntries("proj-1", { kind: "search", pinnedOnly: true, limit: 25 })
    expect(list.items[0]?.entryId).toBe("e-1")
    expect(stub.requests[1]?.url).toContain("kind=search")
    expect(stub.requests[1]?.url).toContain("pinned_only=true")

    await pinProjectCacheEntry("proj-1", "e-1", true)
    expect(stub.requests[2]?.method).toBe("PATCH")
    expect(stub.requests[2]?.body).toEqual({ pinned: true })

    await deleteProjectCacheEntry("proj-1", "e-1")
    expect(stub.requests[3]?.method).toBe("DELETE")

    const swept = await cleanupProjectCache("proj-1")
    expect(swept.expiredRemoved).toBe(2)

    const purged = await purgeProjectCache("proj-1", { category: "dynamic", includePinned: false })
    expect(purged.purgedRemoved).toBe(1)
    expect(stub.requests[5]?.url).toBe("/api/v1/projects/proj-1/cache?category=dynamic")
  })

  it("sends target-scoped connection test payloads and handles config update & SystemOne", async () => {
    const stub = installFetchStub((req) => {
      if (req.url === "/api/v1/system/cache/config") return ok(SAMPLE_SYSTEM_CONFIG_WIRE)
      if (req.url === "/api/v1/system/cache/test-connection") {
        return ok({
          target: "embedding",
          ok: true,
          latency_ms: 42.1,
          detail: "TEI healthy",
          detected_dimensions: 512,
          configured_dimensions: 512,
          dimension_mismatch: false,
          tested_at: "2026-12-10T02:00:00Z",
        })
      }
      return ok({
        category: "realtime",
        sub_category: "financial_price",
        recommended_ttl_seconds: 0,
        confidence: 0.96,
        source: "systemone_mock",
        reason: "Live market quote",
        cacheable: false,
      })
    })

    const cfg = await getSystemCacheConfig()
    expect(cfg.config.embeddingDimensions).toBe(512)

    await updateSystemCacheConfig({
      expectedRevision: 3,
      config: { ...cfg.config, qdrantCollection: "  polyweb_semantic_cache  " },
      qdrantApiKey: "secret-qdrant-key",
    })
    expect(stub.requests[1]?.method).toBe("PUT")
    const putBody = stub.requests[1]?.body as {
      qdrant_api_key: string
      config: { qdrant_collection: string }
    }
    expect(putBody.qdrant_api_key).toBe("secret-qdrant-key")
    expect(putBody.config.qdrant_collection).toBe("polyweb_semantic_cache")

    const probe = await testCacheConnection({
      target: "embedding",
      embeddingBackend: "tei",
      embeddingBaseUrl: "http://tei:8080",
      embeddingDimensions: 512,
      qdrantApiKey: "should-never-be-sent",
    })
    expect(probe.ok).toBe(true)
    expect(probe.detectedDimensions).toBe(512)
    expect(stub.requests[2]?.body).toEqual({
      target: "embedding",
      embedding_backend: "tei",
      embedding_base_url: "http://tei:8080",
      embedding_dimensions: 512,
    })

    const cls = await classifyQuerySystemOne("AAPL stock price", "systemone_mock")
    expect(cls.category).toBe("realtime")
    expect(cls.cacheable).toBe(false)
  })
})
