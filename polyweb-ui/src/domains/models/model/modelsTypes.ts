/** Wire contracts for the shared Model & Intelligence Registry system and project endpoints. */

export const CAPABILITY_SLOTS = ["embedding", "rerank", "decisions", "llm"] as const
/** One model capability slot; `llm` is reserved and not edited in the UI yet. */
export type CapabilitySlot = (typeof CAPABILITY_SLOTS)[number]
export const ACTIVE_CAPABILITIES = ["embedding", "rerank", "decisions"] as const
/** A capability the admin screens edit today. */
export type ActiveCapability = (typeof ACTIVE_CAPABILITIES)[number]

export const DEPLOYMENT_MODES = ["cloud", "local", "self_hosted", "custom"] as const
export type DeploymentMode = (typeof DEPLOYMENT_MODES)[number]

export const MODEL_PROTOCOLS = ["none", "openai_compat", "tei", "fastembed", "cohere_v2", "heuristic", "systemone_http", "systemone_mock", "gemini"] as const
export type ModelProtocol = (typeof MODEL_PROTOCOLS)[number]

/** Protocols the backend accepts per slot (mirrors the server-side slot validator). */
export const SLOT_PROTOCOLS: Record<CapabilitySlot, readonly ModelProtocol[]> = {
  embedding: ["none", "openai_compat", "tei", "fastembed"],
  rerank: ["none", "tei", "cohere_v2", "openai_compat"],
  decisions: ["none", "heuristic", "systemone_http", "systemone_mock", "gemini"],
  llm: ["none", "openai_compat"],
}

/** A provider preset served by the backend; the UI never hardcodes the catalog. */
export interface ModelProviderPreset {
  id: string
  label: string
  deployment_mode: DeploymentMode
  protocol: ModelProtocol
  capability_protocols: Partial<Record<CapabilitySlot, ModelProtocol>>
  default_base_url: string | null
  /** Per-capability endpoints that differ from `default_base_url` (e.g. a compatibility path for one slot). */
  capability_base_urls: Partial<Record<CapabilitySlot, string>>
  discovery_strategy: string
  requires_api_key: boolean
  supports_keyless: boolean
  docs_url: string | null
  api_key_url: string | null
  supported_capabilities: CapabilitySlot[]
}

/** The saved binding of one capability; the key itself is write-only and never returned. */
export interface CapabilityBinding {
  enabled: boolean
  deployment_mode: DeploymentMode
  provider_preset: string
  backend: ModelProtocol
  base_url: string | null
  model: string | null
  dimensions: number | null
  timeout_ms: number
  api_key_configured: boolean
  api_key_hint: string | null
  vault_slot: string | null
  vault_origin: string | null
}

export interface SystemModelsConfig {
  revision: number
  vault_revision: number
  embedding: CapabilityBinding
  rerank: CapabilityBinding
  decisions: CapabilityBinding
  llm: CapabilityBinding | null
  allow_private_endpoints: boolean
  embedding_fingerprint: string | null
}

export interface SystemModelsConfigResponse extends SystemModelsConfig {
  presets: ModelProviderPreset[]
}

export interface ProjectModelsConfig {
  project_id: string
  /** The project settings revision, shared with `PUT /projects/{id}/settings`. */
  revision: number
  vault_revision: number
  embedding: CapabilityBinding | null
  rerank: CapabilityBinding | null
  decisions: CapabilityBinding | null
  llm: CapabilityBinding | null
  system_defaults: SystemModelsConfig | null
}

/** A full binding write; `api_key` and `clear_api_key` are write-only. */
export interface CapabilityBindingUpdate {
  enabled: boolean
  deployment_mode: DeploymentMode
  provider_preset: string
  backend: ModelProtocol
  base_url: string | null
  model: string | null
  dimensions: number | null
  timeout_ms: number
  api_key?: string
  clear_api_key?: boolean
}

/** A CAS write; an omitted slot stays unchanged, and a project slot set to null inherits the system again. */
export type ProjectModelsConfigUpdate = { expected_revision: number } & Partial<Record<CapabilitySlot, CapabilityBindingUpdate | null>>
export type SystemModelsConfigUpdate = { expected_revision: number; allow_private_endpoints?: boolean } & Partial<Record<ActiveCapability, CapabilityBindingUpdate>>

export interface ModelDiscoveryRequest {
  capability: CapabilitySlot
  provider_preset: string
  deployment_mode: DeploymentMode
  base_url?: string | null
  api_key?: string
  refresh?: boolean
  project_id?: string | null
}

export interface DiscoveredModel {
  id: string
  name: string
  provider: string
  description: string | null
  context_length: number | null
  dimensions: number | null
  pricing: Record<string, string> | null
  capabilities: CapabilitySlot[]
  raw_id: string
}

export interface ModelDiscoveryResponse {
  ok: boolean
  models: DiscoveredModel[]
  provider_preset: string
  capability: CapabilitySlot
  endpoint_url: string | null
  cached: boolean
  fetched_at: string
  manual_entry_allowed: boolean
  error: string | null
  status_code: number | null
}

export interface ModelConnectionTestRequest {
  capability: CapabilitySlot
  provider_preset?: string | null
  deployment_mode?: DeploymentMode | null
  backend?: ModelProtocol | null
  base_url?: string | null
  model?: string | null
  dimensions?: number | null
  timeout_ms?: number | null
  api_key?: string
  project_id?: string | null
  query?: string
  documents?: string[]
  choices?: string[]
}

export interface ModelConnectionTestResponse {
  ok: boolean
  capability: CapabilitySlot
  latency_ms: number
  dimensions: number | null
  configured_dimensions: number | null
  dimension_mismatch: boolean
  score: number | null
  decision: Record<string, unknown> | null
  details: string | null
  error: string | null
  tested_at: string
}
