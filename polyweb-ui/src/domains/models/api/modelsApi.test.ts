import { afterEach, describe, expect, it, vi } from "vitest"
import { installFetchStub, ok } from "@/test/fetchMock"
import { getSystemModelsConfig, updateSystemModelsConfig } from "./modelsApi"

const BINDING = {
  enabled: true, deployment_mode: "cloud", provider_preset: "openrouter", backend: "openai_compat",
  base_url: "https://openrouter.ai/api/v1", model: "baai/bge-m3", dimensions: 1024, timeout_ms: 5000,
  api_key_configured: true, api_key_hint: "****1234", vault_slot: "cache.embedding.r1", vault_origin: "https://openrouter.ai:443",
}

const PRESET = {
  id: "openrouter", label: "OpenRouter", deployment_mode: "cloud", protocol: "openai_compat",
  capability_protocols: { decisions: "systemone_http" }, default_base_url: "https://openrouter.ai/api/v1",
  capability_base_urls: { decisions: "https://openrouter.ai" }, discovery_strategy: "openrouter_models",
  requires_api_key: true, supports_keyless: false, docs_url: "https://openrouter.ai/docs",
  api_key_url: "https://openrouter.ai/keys", supported_capabilities: ["embedding", "rerank", "decisions", "llm"],
}

const SYSTEM_PAYLOAD = {
  revision: 2, vault_revision: 1, allow_private_endpoints: true, embedding_fingerprint: "fp-1",
  embedding: BINDING, rerank: { ...BINDING, enabled: false, backend: "none", dimensions: null },
  decisions: { ...BINDING, enabled: false, backend: "heuristic", base_url: null, model: null, dimensions: null },
  llm: null, presets: [PRESET],
}

describe("modelsApi (system config)", () => {
  afterEach(() => {
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  it("decodes GET and PUT /api/v1/system/models/config", async () => {
    const stub = installFetchStub(() => ok(SYSTEM_PAYLOAD))
    const cfg = await getSystemModelsConfig()
    expect(cfg.revision).toBe(2)
    expect(cfg.presets[0]?.id).toBe("openrouter")

    const updated = await updateSystemModelsConfig({ expected_revision: 2, allow_private_endpoints: false })
    expect(updated.revision).toBe(2)
    expect(stub.requests).toHaveLength(2)
  })
})
