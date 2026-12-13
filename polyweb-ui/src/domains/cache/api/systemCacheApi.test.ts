import { afterEach, describe, expect, it, vi } from "vitest"
import { getSystemCacheConfig, updateSystemCacheConfig } from "@/domains/cache/api/systemCacheApi"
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
  secrets: {
    qdrant_configured: true,
    embedding_configured: true,
    rerank_configured: false,
    classifier_configured: true,
  },
  namespace_reset_notice: false,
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
})
