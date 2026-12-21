/** Pure editing model for one capability binding: drafts, preset application, validation, diffs, and write payloads. */
import { ENDPOINT_URL_ERROR, isValidEndpointUrl } from "@/shared/lib/endpointUrl"
import {
  DEPLOYMENT_MODES, SLOT_PROTOCOLS,
  type ActiveCapability, type CapabilityBinding, type CapabilityBindingUpdate, type DeploymentMode,
  type ModelConnectionTestRequest, type ModelProtocol, type ModelProviderPreset,
} from "./modelsTypes"

/** The editable side of a binding plus its write-only key draft. */
export interface BindingDraft {
  enabled: boolean
  deployment_mode: DeploymentMode
  provider_preset: string
  backend: ModelProtocol
  base_url: string
  model: string
  /** Raw dimensions input (embedding only); parsed on save. */
  dimensions: string
  timeout_ms: number
  api_key: string
  clear_api_key: boolean
}
type BindingField = "base_url" | "dimensions"
export type BindingErrors = Partial<Record<BindingField, string>>

const DIMENSIONS_ERROR = "Enter a whole number from 64 to 4,096"
const KEYLESS_PROTOCOLS: readonly ModelProtocol[] = ["none", "fastembed", "heuristic", "systemone_mock"]

/** Whether a protocol talks to an HTTP endpoint (URL, key, and discovery apply). */
export const usesEndpoint = (backend: ModelProtocol): boolean => !KEYLESS_PROTOCOLS.includes(backend)
/** Whether a binding does real work: on, with a provider protocol (built-in rules do not count). */
export const isBindingActive = (b: Pick<CapabilityBinding, "enabled" | "backend">): boolean =>
  b.enabled && b.backend !== "none" && b.backend !== "heuristic" && b.backend !== "systemone_mock"

function protocolFor(preset: ModelProviderPreset, capability: ActiveCapability): ModelProtocol {
  const preferred = preset.capability_protocols[capability] ?? preset.protocol
  if (SLOT_PROTOCOLS[capability].includes(preferred)) return preferred
  return capability === "decisions" ? "systemone_http" : "openai_compat"
}

/** HTTP protocols a slot accepts, offered by the editable Protocol field. */
export const endpointProtocols = (capability: ActiveCapability): ModelProtocol[] => SLOT_PROTOCOLS[capability].filter(usesEndpoint)

/** The endpoint a preset uses for one capability: its per-capability URL, else its default, else none. */
export const presetBaseUrl = (preset: ModelProviderPreset | null, capability: ActiveCapability): string | null =>
  preset ? (preset.capability_base_urls[capability] ?? preset.default_base_url) : null

/** Presets that serve a capability in one deployment mode, in backend order. */
export const presetsFor = (presets: readonly ModelProviderPreset[], capability: ActiveCapability, mode: DeploymentMode): ModelProviderPreset[] =>
  presets.filter((p) => p.deployment_mode === mode && p.supported_capabilities.includes(capability))
export const findPreset = (presets: readonly ModelProviderPreset[], id: string): ModelProviderPreset | null => presets.find((p) => p.id === id) ?? null

export function draftFromBinding(binding: CapabilityBinding): BindingDraft {
  return {
    enabled: binding.enabled, deployment_mode: binding.deployment_mode, provider_preset: binding.provider_preset, backend: binding.backend,
    base_url: binding.base_url ?? "", model: binding.model ?? "", dimensions: binding.dimensions === null ? "" : String(binding.dimensions),
    timeout_ms: binding.timeout_ms, api_key: "", clear_api_key: false,
  }
}

/** Prefill protocol and endpoint from a preset; every field stays editable afterwards. A new provider drops the model and typed key. */
export function applyPreset(draft: BindingDraft, preset: ModelProviderPreset, capability: ActiveCapability): BindingDraft {
  if (draft.provider_preset === preset.id && draft.deployment_mode === preset.deployment_mode) return draft
  return {
    ...draft, enabled: true, deployment_mode: preset.deployment_mode, provider_preset: preset.id, backend: protocolFor(preset, capability),
    base_url: presetBaseUrl(preset, capability) ?? "", model: "", api_key: "", clear_api_key: false,
  }
}

/** Switch deployment mode and select its first matching provider. */
export function applyMode(draft: BindingDraft, mode: DeploymentMode, presets: readonly ModelProviderPreset[], capability: ActiveCapability): BindingDraft {
  const first = presetsFor(presets, capability, mode)[0]
  return first ? applyPreset(draft, first, capability) : { ...draft, deployment_mode: mode, clear_api_key: false }
}

const defaultDimensions = (d: BindingDraft, c: ActiveCapability): string => (c === "embedding" ? d.dimensions.trim() || "512" : d.dimensions)
const matchesDraftPreset = (p: ModelProviderPreset | null, d: BindingDraft, c: ActiveCapability): p is ModelProviderPreset =>
  p !== null && p.deployment_mode === d.deployment_mode && p.supported_capabilities.includes(c)
/** Turn a capability on or off; turning on a slot without a provider protocol applies the first preset of its mode. */
export function applyEnabled(draft: BindingDraft, enabled: boolean, presets: readonly ModelProviderPreset[], capability: ActiveCapability): BindingDraft {
  if (!enabled) return { ...draft, enabled: false }
  const dimensions = defaultDimensions(draft, capability)
  if (isBindingActive({ enabled: true, backend: draft.backend })) return { ...draft, enabled: true, dimensions }
  const preset = findPreset(presets, draft.provider_preset)
  if (matchesDraftPreset(preset, draft, capability)) {
    const base_url = draft.base_url.trim() || presetBaseUrl(preset, capability) || ""
    return { ...draft, enabled: true, backend: protocolFor(preset, capability), base_url, dimensions, clear_api_key: false }
  }
  const hasProviders = (mode: DeploymentMode) => presetsFor(presets, capability, mode).length > 0
  const mode = hasProviders(draft.deployment_mode) ? draft.deployment_mode : (DEPLOYMENT_MODES.find(hasProviders) ?? draft.deployment_mode)
  return { ...applyMode({ ...draft, provider_preset: "", dimensions }, mode, presets, capability), enabled: true }
}

function parseDimensions(raw: string): number | null {
  const trimmed = raw.trim()
  if (!/^\d+$/.test(trimmed)) return null
  const num = Number(trimmed)
  return Number.isSafeInteger(num) && num >= 64 && num <= 4096 ? num : null
}

const DEFAULT_DECISIONS_URLS: Partial<Record<ModelProtocol, string>> = {
  systemone_http: "https://openrouter.ai",
  gemini: "https://generativelanguage.googleapis.com/v1beta",
}

function effectiveEndpointUrl(capability: ActiveCapability, backend: ModelProtocol, baseUrl: string | null): string | null {
  const cleanUrl = baseUrl?.trim() || null
  if (!usesEndpoint(backend)) return null
  if (cleanUrl !== null) return cleanUrl
  return capability === "decisions" ? (DEFAULT_DECISIONS_URLS[backend] ?? null) : null
}

export function validateDraft(draft: BindingDraft, capability: ActiveCapability): BindingErrors {
  const errors: BindingErrors = {}
  if (!isBindingActive(draft)) return errors
  const needsUrl = !(capability === "decisions" && draft.backend in DEFAULT_DECISIONS_URLS)
  if (usesEndpoint(draft.backend) && ((needsUrl && !draft.base_url.trim()) || !isValidEndpointUrl(draft.base_url))) {
    errors.base_url = ENDPOINT_URL_ERROR
  }
  if (capability === "embedding" && parseDimensions(draft.dimensions) === null) errors.dimensions = DIMENSIONS_ERROR
  return errors
}

function endpointOrigin(raw: string | null): string | null {
  const text = raw?.trim()
  if (!text) return null
  try {
    const url = new URL(text)
    return url.protocol === "http:" || url.protocol === "https:" ? url.origin.toLowerCase() : null
  } catch {
    return null
  }
}

export function storedKeyWillDrop(saved: CapabilityBinding | null, draft: BindingDraft, capability: ActiveCapability): boolean {
  if (!saved?.api_key_configured || draft.api_key.trim() || draft.clear_api_key) return false
  const savedOrigin = endpointOrigin(saved.vault_origin) ?? endpointOrigin(effectiveEndpointUrl(capability, saved.backend, saved.base_url))
  return savedOrigin !== null && endpointOrigin(effectiveEndpointUrl(capability, draft.backend, draft.base_url)) !== savedOrigin
}

const clean = (value: string): string | null => value.trim() || null
function normalized(draft: BindingDraft, capability: ActiveCapability) {
  const endpoint = usesEndpoint(draft.backend)
  const rawUrl = clean(draft.base_url)
  const safeUrl = draft.enabled || rawUrl === null || isValidEndpointUrl(rawUrl) ? rawUrl : null
  return {
    enabled: draft.enabled, deployment_mode: draft.deployment_mode, provider_preset: draft.provider_preset || "custom", backend: draft.backend,
    base_url: endpoint ? safeUrl : null, model: clean(draft.model),
    dimensions: capability === "embedding" ? parseDimensions(draft.dimensions) : null, timeout_ms: draft.timeout_ms,
  }
}

export function toBindingUpdate(draft: BindingDraft, capability: ActiveCapability): CapabilityBindingUpdate {
  const update: CapabilityBindingUpdate = normalized(draft, capability)
  const key = draft.api_key.trim()
  if (draft.clear_api_key) return { ...update, clear_api_key: true }
  return draft.enabled && key && usesEndpoint(draft.backend) ? { ...update, api_key: key } : update
}

export function countDraftChanges(saved: CapabilityBinding | null, draft: BindingDraft, capability: ActiveCapability): number {
  const next = normalized(draft, capability)
  const secret = draft.clear_api_key || (usesEndpoint(draft.backend) && draft.api_key.trim().length > 0) ? 1 : 0
  if (saved === null) return 1 + secret
  const base = normalized(draftFromBinding(saved), capability)
  return (Object.keys(next) as Array<keyof typeof next>).filter((k) => next[k] !== base[k]).length + secret
}

export function embeddingFingerprintChanges(saved: CapabilityBinding, draft: BindingDraft): boolean {
  const next = normalized(draft, "embedding"), base = normalized(draftFromBinding(saved), "embedding")
  if (!isBindingActive(saved) && !isBindingActive(next)) return false
  return next.enabled !== base.enabled || next.backend !== base.backend || next.model !== base.model || next.dimensions !== base.dimensions
}

/** A draft-capable probe: typed keys go out inline, otherwise the server uses the origin-matched stored key. */
export function toProbeRequest(draft: BindingDraft, capability: ActiveCapability, extra: Partial<ModelConnectionTestRequest> = {}): ModelConnectionTestRequest {
  const n = normalized(draft, capability), key = draft.clear_api_key ? "" : draft.api_key.trim()
  return {
    capability, provider_preset: n.provider_preset, deployment_mode: n.deployment_mode, backend: n.backend, base_url: n.base_url, model: n.model,
    dimensions: n.dimensions, timeout_ms: n.timeout_ms, ...(key && usesEndpoint(draft.backend) ? { api_key: key } : {}), ...extra,
  }
}

/** Type a new key; typing un-ticks a pending clear. */
export const withKey = (draft: BindingDraft, value: string): BindingDraft => ({ ...draft, api_key: value, clear_api_key: value ? false : draft.clear_api_key })
/** Tick or un-tick clearing the stored key; clearing drops any typed key. */
export const withClear = (draft: BindingDraft, clear: boolean): BindingDraft => ({ ...draft, clear_api_key: clear, api_key: clear ? "" : draft.api_key })
/** Pick a model; an embedding model that reports its vector size also sets the dimensions. */
export function withModel(draft: BindingDraft, capability: ActiveCapability, modelId: string, dimensions: number | null): BindingDraft {
  const dims = capability === "embedding" && dimensions !== null ? String(dimensions) : draft.dimensions
  return { ...draft, model: modelId, dimensions: dims }
}
/** Restore the provider's default endpoint (when one exists) and clear the model choice. */
export const resetToPreset = (draft: BindingDraft, preset: ModelProviderPreset | null, capability: ActiveCapability): BindingDraft =>
  ({ ...draft, base_url: presetBaseUrl(preset, capability) ?? draft.base_url, model: "" })
