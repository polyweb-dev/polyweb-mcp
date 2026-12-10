import { describe, expect, it } from "vitest"
import type { CacheSystemConfigResponse, SystemCacheConfig } from "@/domains/cache"
import {
  buildConnectionTestRequest,
  buildSystemConfigUpdate,
  EMPTY_SECRET_DRAFTS,
  willResetVectorNamespace,
} from "./systemCacheForm"

const BASE_CONFIG: SystemCacheConfig = {
  backend: "qdrant",
  qdrantUrl: "http://qdrant:6333",
  qdrantGrpcPort: 6334,
  qdrantPreferGrpc: true,
  qdrantCollection: "polyweb_semantic_cache",
  qdrantCredentialId: null,
  retrievalMode: "hybrid",
  embeddingBackend: "tei",
  embeddingBaseUrl: "http://tei:8080",
  embeddingModel: "jina-v2-small",
  embeddingDimensions: 512,
  embeddingCredentialId: null,
  rerankBackend: "http",
  rerankProtocol: "tei",
  rerankBaseUrl: "http://rerank:8080",
  rerankModel: "ms-marco",
  rerankCredentialId: null,
  classifierBackend: "systemone_mock",
  classifierBaseUrl: null,
  classifierModel: null,
  classifierCredentialId: null,
  lookupTimeoutMs: 500,
  maxCacheBytes: 536870912,
  maxEntries: 50000,
  cleanupIntervalSeconds: 300,
}

describe("systemCacheForm helpers", () => {
  it("detects embedding fingerprint changes that reset the vector namespace", () => {
    expect(willResetVectorNamespace(BASE_CONFIG, { ...BASE_CONFIG })).toBe(false)
    expect(
      willResetVectorNamespace(BASE_CONFIG, { ...BASE_CONFIG, embeddingDimensions: 768 })
    ).toBe(true)
    expect(
      willResetVectorNamespace(BASE_CONFIG, { ...BASE_CONFIG, embeddingModel: "bge-small" })
    ).toBe(true)
    expect(
      willResetVectorNamespace(
        { ...BASE_CONFIG, embeddingBackend: "none" },
        { ...BASE_CONFIG, embeddingBackend: "none" }
      )
    ).toBe(false)
  })

  it("builds connection probe and update payloads with optional vault keys", () => {
    const probe = buildConnectionTestRequest("vector_store", BASE_CONFIG, {
      ...EMPTY_SECRET_DRAFTS,
      qdrant: "q-key",
    })
    expect(probe.target).toBe("vector_store")
    expect(probe.qdrantApiKey).toBe("q-key")
    expect(probe.embeddingApiKey).toBeUndefined()

    const current: CacheSystemConfigResponse = {
      revision: 7,
      config: BASE_CONFIG,
      embeddingFingerprint: "tei:jina-v2-small:512",
      secrets: {
        qdrantConfigured: true,
        embeddingConfigured: false,
        rerankConfigured: false,
        classifierConfigured: false,
      },
      namespaceResetNotice: false,
    }
    const update = buildSystemConfigUpdate(current, BASE_CONFIG, {
      ...EMPTY_SECRET_DRAFTS,
      clearQdrant: true,
      embedding: "emb-key",
    })
    expect(update.expectedRevision).toBe(7)
    expect(update.clearQdrantApiKey).toBe(true)
    expect(update.embeddingApiKey).toBe("emb-key")
  })
})
