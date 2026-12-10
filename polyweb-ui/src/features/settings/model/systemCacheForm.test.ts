import { describe, expect, it } from "vitest"
import type { CacheSystemConfigResponse, SystemCacheConfig } from "@/domains/cache"
import {
  buildConnectionTestRequest,
  buildSystemConfigUpdate,
  EMPTY_SECRET_DRAFTS,
  isValidQdrantCollection,
  willResetVectorNamespace,
} from "./systemCacheForm"

const BASE_CONFIG: SystemCacheConfig = {
  backend: "qdrant",
  qdrantUrl: "http://qdrant:6333",
  qdrantCollection: "polyweb_semantic_cache",
  retrievalMode: "hybrid",
  embeddingBackend: "tei",
  embeddingBaseUrl: "http://tei:8080",
  embeddingModel: "jina-v2-small",
  embeddingDimensions: 512,
  rerankBackend: "tei",
  rerankBaseUrl: "http://rerank:8080",
  rerankModel: "ms-marco",
  classifierBackend: "systemone_mock",
  classifierBaseUrl: null,
  classifierModel: null,
  vaultRevision: 1,
  lookupTimeoutMs: 500,
  maxCacheBytes: 536870912,
  maxEntries: 50000,
  cleanupIntervalSeconds: 300,
}

describe("systemCacheForm helpers", () => {
  it("validates Qdrant collection names against backend regex", () => {
    expect(isValidQdrantCollection("polyweb_semantic_cache")).toBe(true)
    expect(isValidQdrantCollection("")).toBe(false)
    expect(isValidQdrantCollection("../evil")).toBe(false)
    expect(isValidQdrantCollection("bad?query=1")).toBe(false)
  })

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

  it("scopes connection probe payloads strictly to the probed target", () => {
    const allDraftSecrets = {
      ...EMPTY_SECRET_DRAFTS,
      qdrant: "q-key",
      embedding: "emb-key",
      rerank: "rr-key",
      classifier: "clf-key",
    }
    const embedProbe = buildConnectionTestRequest("embedding", BASE_CONFIG, allDraftSecrets)
    expect(embedProbe).toEqual({
      target: "embedding",
      embeddingBackend: "tei",
      embeddingBaseUrl: "http://tei:8080",
      embeddingModel: "jina-v2-small",
      embeddingDimensions: 512,
      embeddingApiKey: "emb-key",
    })
    expect(embedProbe.qdrantApiKey).toBeUndefined()
    expect(embedProbe.rerankApiKey).toBeUndefined()
    expect(embedProbe.classifierApiKey).toBeUndefined()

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
