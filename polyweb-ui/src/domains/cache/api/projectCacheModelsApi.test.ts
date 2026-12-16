import { afterEach, describe, expect, it, vi } from "vitest"
import {
  getProjectCacheModels, testProjectCacheModelConnection, updateProjectCacheModels,
} from "@/domains/cache/api/projectCacheModelsApi"
import type { ProjectCacheModelsResponse } from "@/domains/cache/model/projectCacheModelsTypes"
import { installFetchStub, ok } from "@/test/fetchMock"

const PID = "11111111-1111-4111-8111-111111111111"

const VALID_MODELS: ProjectCacheModelsResponse = {
  project_id: PID,
  revision: 2,
  config: {
    rerank_backend: "openai_compat",
    rerank_base_url: "https://openrouter.ai/api/v1",
    rerank_model: "mongodb/rerank-3-lite",
    classifier_backend: null,
    classifier_base_url: null,
    classifier_model: null,
  },
  system_defaults: {
    rerank_backend: "none",
    rerank_base_url: null,
    rerank_model: null,
    classifier_backend: "heuristic",
    classifier_base_url: null,
    classifier_model: null,
  },
  secrets: { rerank_configured: true, classifier_configured: false },
}

const VALID_PROBE = {
  target: "rerank",
  ok: true,
  latency_ms: 14.5,
  detail: "Reranker reachable",
  detected_dimensions: null,
  configured_dimensions: null,
  dimension_mismatch: false,
  tested_at: "2026-12-16T00:00:00Z",
}

afterEach(() => vi.unstubAllGlobals())

describe("projectCacheModelsApi", () => {
  it("decodes valid GET/PUT/POST responses and routes to the encoded project path", async () => {
    const stub = installFetchStub((req) => {
      if (req.url === `/api/v1/projects/${PID}/cache/models` && req.method === "GET") return ok(VALID_MODELS)
      if (req.url === `/api/v1/projects/${PID}/cache/models` && req.method === "PUT") return ok({ ...VALID_MODELS, revision: 3 })
      if (req.url === `/api/v1/projects/${PID}/cache/models/test-connection` && req.method === "POST") return ok(VALID_PROBE)
      return ok({}, 404)
    })

    const loaded = await getProjectCacheModels(PID)
    expect(loaded).toEqual(VALID_MODELS)
    const updated = await updateProjectCacheModels(PID, { expected_revision: 2, config: VALID_MODELS.config })
    expect(updated.revision).toBe(3)
    const probed = await testProjectCacheModelConnection(PID, { target: "rerank" })
    expect(probed.ok).toBe(true)
    expect(stub.requests).toHaveLength(3)
  })

  it("rejects malformed project cache model envelopes instead of silently defaulting", async () => {
    const badPayloads: unknown[] = [
      { ...VALID_MODELS, project_id: "   " },
      { ...VALID_MODELS, config: null },
      { ...VALID_MODELS, config: [] },
      { ...VALID_MODELS, config: { ...VALID_MODELS.config, rerank_backend: "invalid" } },
      { ...VALID_MODELS, system_defaults: null },
      { ...VALID_MODELS, secrets: null },
      { ...VALID_MODELS, secrets: { rerank_configured: "true", classifier_configured: false } },
    ]
    for (const payload of badPayloads) {
      installFetchStub(() => ok(payload))
      await expect(getProjectCacheModels(PID)).rejects.toThrow(/project cache models/i)
    }
  })

  it("rejects malformed probe responses (wrong target, non-boolean mismatch, invalid dimensions)", async () => {
    const badProbes: unknown[] = [
      { ...VALID_PROBE, target: "embedding" },
      { ...VALID_PROBE, dimension_mismatch: "false" },
      { ...VALID_PROBE, detected_dimensions: "512" },
      { ...VALID_PROBE, detected_dimensions: 0 },
      { ...VALID_PROBE, configured_dimensions: 1.5 },
    ]
    for (const payload of badProbes) {
      installFetchStub(() => ok(payload))
      await expect(testProjectCacheModelConnection(PID, { target: "rerank" })).rejects.toThrow(/project cache model connection test/i)
    }
  })
})
