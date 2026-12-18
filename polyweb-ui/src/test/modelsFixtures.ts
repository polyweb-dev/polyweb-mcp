/** Wire fixtures for the Model & Intelligence Registry endpoints. */
import type { CapabilityBinding, ModelProviderPreset, ProjectModelsConfig, SystemModelsConfigResponse } from "@/domains/models"

export function bindingFixture(overrides: Partial<CapabilityBinding> = {}): CapabilityBinding {
  return {
    enabled: true, deployment_mode: "cloud", provider_preset: "openrouter", backend: "openai_compat", base_url: "https://openrouter.ai/api/v1",
    model: "baai/bge-m3", dimensions: null, timeout_ms: 5000, api_key_configured: false, api_key_hint: null, vault_slot: null, vault_origin: null,
    ...overrides,
  }
}

function presetFixture(overrides: Partial<ModelProviderPreset> & Pick<ModelProviderPreset, "id" | "label">): ModelProviderPreset {
  return {
    deployment_mode: "cloud", protocol: "openai_compat", capability_protocols: {}, default_base_url: null, capability_base_urls: {}, discovery_strategy: "openai_models",
    requires_api_key: true, supports_keyless: false, docs_url: null, api_key_url: null, supported_capabilities: ["embedding", "rerank", "llm"],
    ...overrides,
  }
}

/** A slice of the backend catalog: cloud, local, self-hosted, and custom providers. */
export const PRESETS_FIXTURE: ModelProviderPreset[] = [
  presetFixture({
    id: "openrouter", label: "OpenRouter", default_base_url: "https://openrouter.ai", capability_base_urls: { decisions: "https://openrouter.ai" }, discovery_strategy: "openrouter_models",
    capability_protocols: { decisions: "systemone_http" }, api_key_url: "https://openrouter.ai/keys", supported_capabilities: ["embedding", "rerank", "decisions", "llm"],
  }),
  presetFixture({
    id: "cohere", label: "Cohere", default_base_url: "https://api.cohere.com", capability_base_urls: { embedding: "https://api.cohere.com/compatibility/v1" }, capability_protocols: { rerank: "cohere_v2" }, api_key_url: "https://dashboard.cohere.com/api-keys",
  }),
  presetFixture({ id: "fastembed", label: "FastEmbed (Local ONNX)", deployment_mode: "local", protocol: "fastembed", requires_api_key: false, supports_keyless: true, supported_capabilities: ["embedding"] }),
  presetFixture({ id: "ollama", label: "Ollama", deployment_mode: "local", default_base_url: "http://localhost:11434/v1", requires_api_key: false, supports_keyless: true, supported_capabilities: ["embedding", "llm"] }),
  presetFixture({ id: "tei", label: "Text Embeddings Inference (TEI)", deployment_mode: "self_hosted", protocol: "tei", default_base_url: "http://localhost:8080", requires_api_key: false, supports_keyless: true, supported_capabilities: ["embedding", "rerank"] }),
  presetFixture({
    id: "local_systemone", label: "Local SystemOne / Decisions", deployment_mode: "self_hosted", protocol: "systemone_http", default_base_url: "http://localhost:8080",
    requires_api_key: false, supports_keyless: true, supported_capabilities: ["decisions"],
  }),
  presetFixture({ id: "custom", label: "Custom Endpoint", deployment_mode: "custom", requires_api_key: false, supports_keyless: true, supported_capabilities: ["embedding", "rerank", "decisions", "llm"] }),
]

export function systemModelsFixture(overrides: Partial<SystemModelsConfigResponse> = {}): SystemModelsConfigResponse {
  return {
    revision: 3, vault_revision: 1,
    embedding: bindingFixture({ dimensions: 1024, api_key_configured: true, api_key_hint: "****wxyz", vault_slot: "models.system.embedding.r1", vault_origin: "https://openrouter.ai" }),
    rerank: bindingFixture({ enabled: false, deployment_mode: "custom", provider_preset: "custom", backend: "none", base_url: null, model: null }),
    decisions: bindingFixture({ deployment_mode: "local", provider_preset: "custom", backend: "heuristic", base_url: null, model: null }),
    llm: null, allow_private_endpoints: true, embedding_fingerprint: "baai/bge-m3:1024", presets: PRESETS_FIXTURE,
    ...overrides,
  }
}

export function projectModelsFixture(projectId: string, overrides: Partial<ProjectModelsConfig> = {}): ProjectModelsConfig {
  const sys = systemModelsFixture()
  const system = {
    revision: sys.revision, vault_revision: sys.vault_revision, embedding: sys.embedding, rerank: sys.rerank,
    decisions: sys.decisions, llm: sys.llm, allow_private_endpoints: sys.allow_private_endpoints, embedding_fingerprint: sys.embedding_fingerprint,
  }
  return { project_id: projectId, revision: 4, vault_revision: 0, embedding: null, rerank: null, decisions: null, llm: null, system_defaults: system, ...overrides }
}

/** A discovery response listing the given models. */
export function discoveryFixture(models: Array<{ id: string; name?: string; dimensions?: number | null; context_length?: number | null; pricing?: Record<string, string> | null }>, overrides: Record<string, unknown> = {}) {
  return {
    ok: true, provider_preset: "openrouter", capability: "embedding", endpoint_url: "https://openrouter.ai/api/v1/embeddings/models", cached: false,
    fetched_at: "2026-12-18T10:00:00Z", manual_entry_allowed: true, error: null, status_code: null,
    models: models.map((m) => ({
      id: m.id, name: m.name ?? m.id, provider: "openrouter", description: null, context_length: m.context_length ?? null, dimensions: m.dimensions ?? null,
      pricing: m.pricing ?? null, capabilities: ["embedding"], raw_id: m.id,
    })),
    ...overrides,
  }
}

/** A successful connection test response. */
export function probeFixture(overrides: Record<string, unknown> = {}) {
  return {
    ok: true, capability: "embedding", latency_ms: 42.5, dimensions: 1024, configured_dimensions: 1024, dimension_mismatch: false, score: null,
    decision: null, details: "Embedding probe succeeded", error: null, tested_at: "2026-12-18T10:00:00Z", ...overrides,
  }
}
