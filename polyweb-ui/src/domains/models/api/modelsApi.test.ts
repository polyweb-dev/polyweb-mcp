import { afterEach, describe, expect, it, vi } from "vitest"
import {
  discoverModels, getProjectModelsConfig, getSystemModelsConfig, testModelConnection, updateProjectModelsConfig, updateSystemModelsConfig,
} from "@/domains/models/api/modelsApi"
import { err, installFetchStub, ok } from "@/test/fetchMock"
import { bindingFixture, discoveryFixture, probeFixture, projectModelsFixture, systemModelsFixture } from "@/test/modelsFixtures"

const PROJECT_ID = "00000000-0000-4000-8000-0000000000aa"

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe("system models config", () => {
  it("decodes bindings, policy, and the backend preset catalog, dropping malformed presets", async () => {
    const wire = { ...systemModelsFixture(), presets: [...systemModelsFixture().presets, { id: "broken" }], extra_field: "ignored" }
    const stub = installFetchStub(() => ok(wire))
    const config = await getSystemModelsConfig()
    expect(stub.requests[0]).toMatchObject({ url: "/api/v1/system/models/config", method: "GET" })
    expect(config.embedding).toEqual(systemModelsFixture().embedding)
    expect(config.decisions.backend).toBe("heuristic")
    expect(config.embedding_fingerprint).toBe("baai/bge-m3:1024")
    expect(config.presets.map((p) => p.id)).toEqual(systemModelsFixture().presets.map((p) => p.id))
    expect(config.presets[0]?.capability_protocols).toEqual({ decisions: "systemone_http" })
    expect(config.presets.find((p) => p.id === "cohere")?.capability_base_urls).toEqual({ embedding: "https://api.cohere.com/compatibility/v1" })
    expect("extra_field" in config).toBe(false)
  })

  it("rejects a payload whose binding has an unknown protocol", async () => {
    installFetchStub(() => ok({ ...systemModelsFixture(), rerank: { ...bindingFixture(), backend: "mystery" } }))
    await expect(getSystemModelsConfig()).rejects.toThrow("system models config could not be read")
  })

  it("PUTs the CAS update verbatim and decodes the saved config", async () => {
    const stub = installFetchStub(() => ok(systemModelsFixture({ revision: 4 })))
    const update = {
      expected_revision: 3, allow_private_endpoints: false,
      rerank: { enabled: true, deployment_mode: "cloud" as const, provider_preset: "cohere", backend: "cohere_v2" as const, base_url: "https://api.cohere.com", model: "rerank-v3.5", dimensions: null, timeout_ms: 5000, api_key: "sk-live" },
    }
    const saved = await updateSystemModelsConfig(update)
    expect(stub.requests[0]).toMatchObject({ url: "/api/v1/system/models/config", method: "PUT", body: update })
    expect(saved.revision).toBe(4)
  })

  it("surfaces a 409 conflict as an error", async () => {
    installFetchStub(() => err(409, { detail: { code: "SETTINGS_CONFLICT", message: "changed" } }))
    await expect(updateSystemModelsConfig({ expected_revision: 1 })).rejects.toMatchObject({ status: 409 })
  })
})

describe("model discovery", () => {
  it("POSTs the request and decodes models with metadata, dropping rows that do not decode", async () => {
    const wire = discoveryFixture([{ id: "baai/bge-m3", name: "BGE-M3", dimensions: 1024, context_length: 8192, pricing: { prompt: "0.00000001" } }])
    const stub = installFetchStub(() => ok({ ...wire, models: [...wire.models, { id: 7 }] }))
    const request = { capability: "embedding" as const, provider_preset: "openrouter", deployment_mode: "cloud" as const, base_url: "https://openrouter.ai", refresh: true }
    const result = await discoverModels(request)
    expect(stub.requests[0]).toMatchObject({ url: "/api/v1/system/models/discover", method: "POST", body: request })
    expect(result.models).toHaveLength(1)
    expect(result.models[0]).toMatchObject({ id: "baai/bge-m3", name: "BGE-M3", dimensions: 1024, context_length: 8192, pricing: { prompt: "0.00000001" } })
    expect(result.manual_entry_allowed).toBe(true)
  })

  it("keeps a failed discovery's status code and error for the banner", async () => {
    installFetchStub(() => ok(discoveryFixture([], { ok: false, status_code: 401, error: "unauthorized", provider_preset: "custom" })))
    const result = await discoverModels({ capability: "rerank", provider_preset: "custom", deployment_mode: "custom" })
    expect(result).toMatchObject({ ok: false, status_code: 401, error: "unauthorized", models: [] })
  })
})

describe("model connection test", () => {
  it("decodes score and decision readouts", async () => {
    const stub = installFetchStub(() => ok(probeFixture({ capability: "decisions", dimensions: null, configured_dimensions: null, score: 0.91, decision: { category: "realtime", confidence: 0.91 } })))
    const result = await testModelConnection({ capability: "decisions", backend: "systemone_http", query: "btc price" })
    expect(stub.requests[0]?.body).toEqual({ capability: "decisions", backend: "systemone_http", query: "btc price" })
    expect(result).toMatchObject({ ok: true, score: 0.91, decision: { category: "realtime", confidence: 0.91 }, latency_ms: 42.5 })
  })
})

describe("project models config", () => {
  it("GETs and PUTs the project overrides with null slots and system defaults", async () => {
    const stub = installFetchStub((req) => (req.method === "GET" ? ok(projectModelsFixture(PROJECT_ID)) : ok(projectModelsFixture(PROJECT_ID, { revision: 5, rerank: bindingFixture() }))))
    const loaded = await getProjectModelsConfig(PROJECT_ID)
    expect(loaded.rerank).toBeNull()
    expect(loaded.system_defaults?.embedding.model).toBe("baai/bge-m3")
    const saved = await updateProjectModelsConfig(PROJECT_ID, { expected_revision: 4, decisions: null })
    expect(stub.requests.map((r) => [r.method, r.url])).toEqual([
      ["GET", `/api/v1/projects/${PROJECT_ID}/models/config`], ["PUT", `/api/v1/projects/${PROJECT_ID}/models/config`],
    ])
    expect(stub.requests[1]?.body).toEqual({ expected_revision: 4, decisions: null })
    expect(saved.rerank?.provider_preset).toBe("openrouter")
  })
})
