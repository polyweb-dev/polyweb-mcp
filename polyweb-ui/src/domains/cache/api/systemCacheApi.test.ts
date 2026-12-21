import { afterEach, describe, expect, it, vi } from "vitest"
import {
  classifySystemCacheQuery, cleanupSystemCache, getSystemCacheConfig,
  testSystemCacheConnection, updateSystemCacheConfig,
} from "@/domains/cache/api/systemCacheApi"
import type { CacheSystemConfigResponse, CacheSystemConfigUpdate } from "@/domains/cache/model/systemCacheTypes"
import { installFetchStub, ok } from "@/test/fetchMock"

const WIRE_RESPONSE: CacheSystemConfigResponse = {
  revision: 3,
  config: {
    backend: "qdrant",
    qdrant_url: "http://qdrant:6333",
    qdrant_collection: "polyweb_semantic_cache",
    retrieval_mode: "hybrid",
    embedding_backend: "tei",
    embedding_base_url: "http://tei:8080",
    embedding_model: "jinaai/jina-embeddings-v2-small-en",
    embedding_dimensions: 512,
    rerank_backend: "tei",
    rerank_base_url: "http://rerank:8081",
    rerank_model: "BAAI/bge-reranker-v2-m3",
    classifier_backend: "systemone_http",
    classifier_base_url: "https://openrouter.ai",
    classifier_model: "typesafe/jev-1.14",
    vault_revision: 2,
    lookup_timeout_ms: 500,
    max_cache_bytes: 536_870_912,
    max_entries: 50_000,
    cleanup_interval_seconds: 300,
  },
  embedding_fingerprint: "jina:512",
  effective_qdrant_collection: "polyweb_semantic_cache_a1b2c3d4e5f60718",
  secrets: {
    qdrant_configured: true,
    embedding_configured: true,
    rerank_configured: false,
    classifier_configured: true,
  },
  namespace_reset_notice: false,
  allow_private_endpoints: false,
}

afterEach(() => vi.unstubAllGlobals())

describe("systemCacheApi", () => {
  it("decodes GET config and sends exact PUT revision and vault-clear payload", async () => {
    const stub = installFetchStub((req) => {
      if (req.url === "/api/v1/system/cache/config" && req.method === "GET") return ok(WIRE_RESPONSE)
      if (req.url === "/api/v1/system/cache/config" && req.method === "PUT") {
        return ok({ ...WIRE_RESPONSE, revision: 4, namespace_reset_notice: true })
      }
      return ok({}, 404)
    })

    const loaded = await getSystemCacheConfig()
    expect(loaded.revision).toBe(3)
    expect(loaded.secrets.rerank_configured).toBe(false)
    expect(loaded.secrets.qdrant_configured).toBe(true)
    expect(loaded.effective_qdrant_collection).toBe("polyweb_semantic_cache_a1b2c3d4e5f60718")

    const payload: CacheSystemConfigUpdate = {
      expected_revision: 3,
      config: loaded.config,
      clear_qdrant_api_key: true,
      clear_embedding_api_key: false,
      clear_rerank_api_key: false,
      clear_classifier_api_key: false,
    }
    const updated = await updateSystemCacheConfig(payload)
    expect(updated.revision).toBe(4)
    expect(updated.namespace_reset_notice).toBe(true)
    expect(stub.requests[1]?.body).toEqual(payload)
  })

  it("rejects malformed system cache config envelopes at the boundary", async () => {
    installFetchStub(() => ok({ revision: 1, config: { backend: "invalid" } }))
    await expect(getSystemCacheConfig()).rejects.toThrow(/system cache config/i)
  })

  it("picks explicit config fields, normalizes omitted optional strings to null, and drops unknown keys", async () => {
    const rawConfig = { ...WIRE_RESPONSE.config, unknown_extra: "drop-me" } as Record<string, unknown>
    delete rawConfig.qdrant_url
    delete rawConfig.classifier_model
    installFetchStub(() => ok({ ...WIRE_RESPONSE, config: rawConfig }))

    const loaded = await getSystemCacheConfig()
    expect(loaded.config.qdrant_url).toBeNull()
    expect(loaded.config.classifier_model).toBeNull()
    expect("unknown_extra" in loaded.config).toBe(false)
  })

  it("reads an absent, blank, or non-string effective Qdrant collection as null", async () => {
    for (const value of [undefined, "  ", 42]) {
      const raw: Record<string, unknown> = { ...WIRE_RESPONSE, effective_qdrant_collection: value }
      if (value === undefined) delete raw.effective_qdrant_collection
      installFetchStub(() => ok(raw))
      expect((await getSystemCacheConfig()).effective_qdrant_collection).toBeNull()
    }
  })

  it("calls and decodes test-connection, systemone/classify, and cleanup endpoints and rejects malformed responses", async () => {
    const stub = installFetchStub((req) => {
      if (req.url === "/api/v1/system/cache/test-connection" && req.method === "POST") {
        return ok({
          target: "embedding", ok: true, latency_ms: 18.4, detail: "Embedding adapter ready (512d)",
          detected_dimensions: 512, configured_dimensions: 512, dimension_mismatch: false, tested_at: "2026-12-13T00:00:00Z",
        })
      }
      if (req.url === "/api/v1/system/cache/systemone/classify" && req.method === "POST") {
        return ok({
          category: "evergreen", sub_category: "reference_or_concept", recommended_ttl_seconds: 604800,
          confidence: 0.91, source: "systemone_http", reason: "Reference docs", cacheable: true,
          inference_ms: 14.2, cacheable_score: 0.95, model: "typesafe/jev-1.14",
        })
      }
      if (req.url === "/api/v1/system/cache/cleanup" && req.method === "POST") {
        return ok({
          expired_removed: 4, evicted_removed: 0, purged_removed: 0, vector_removed: 2,
          freed_bytes: 12_000, remaining_entries: 96, remaining_bytes: 400_000, ran_at: "2026-12-13T00:00:00Z",
        })
      }
      return ok({}, 404)
    })

    const probe = await testSystemCacheConnection({ target: "embedding", embedding_backend: "tei", embedding_base_url: "http://tei:8080", embedding_dimensions: 512 })
    expect(probe.ok).toBe(true)
    expect(probe.detected_dimensions).toBe(512)
    expect(stub.requests[0]?.body).toEqual({ target: "embedding", embedding_backend: "tei", embedding_base_url: "http://tei:8080", embedding_dimensions: 512 })

    const classified = await classifySystemCacheQuery({ query: "python asyncio docs", backend: "systemone_http", operation: "search" })
    expect(classified.category).toBe("evergreen")
    expect(classified.model).toBe("typesafe/jev-1.14")
    expect(stub.requests[1]?.body).toEqual({ query: "python asyncio docs", backend: "systemone_http", operation: "search" })

    const cleanup = await cleanupSystemCache()
    expect(cleanup.expired_removed).toBe(4)
    expect(stub.requests[2]?.bodyText).toBeUndefined()

    installFetchStub(() => ok({ target: "unknown" }))
    await expect(testSystemCacheConnection({ target: "embedding" })).rejects.toThrow(/cache connection test/i)
    await expect(classifySystemCacheQuery({ query: "hello" })).rejects.toThrow(/cache query classification/i)
    await expect(cleanupSystemCache()).rejects.toThrow(/cache cleanup result/i)
  })
})
