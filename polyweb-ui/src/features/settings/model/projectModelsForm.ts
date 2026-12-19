/** Pure override modes, diffing, and write payload for project model overrides (`/projects/{id}/models/config`). */
import {
  applyEnabled, countDraftChanges, draftFromBinding, isBindingActive, toBindingUpdate, validateDraft,
  type BindingDraft, type BindingErrors, type CapabilityBinding, type ModelProviderPreset, type ProjectModelsConfig, type ProjectModelsConfigUpdate,
} from "@/domains/models"

/** Capabilities a project may override; embeddings stay system-managed to keep one vector space. */
export const PROJECT_MODEL_CAPABILITIES = ["rerank", "decisions"] as const
export type ProjectModelCapability = (typeof PROJECT_MODEL_CAPABILITIES)[number]
/** Follow the system, use the project's own model, or switch the capability off for this project. */
export type OverrideMode = "inherit" | "custom" | "off"
/** `binding` is null while nothing was configured: inheriting, or switched straight from inherit to off. */
export interface OverrideDraft { mode: OverrideMode; binding: BindingDraft | null }
export type OverrideEdits = Partial<Record<ProjectModelCapability, OverrideDraft>>

/** Shown when the caller cannot read the system preset catalog: any OpenAI- or Decisions-compatible endpoint still works. */
export const CUSTOM_ENDPOINT_PRESET: ModelProviderPreset = {
  id: "custom", label: "Custom endpoint", deployment_mode: "custom", protocol: "openai_compat", capability_protocols: {}, default_base_url: null, capability_base_urls: {},
  discovery_strategy: "custom_openai_models", requires_api_key: false, supports_keyless: true, docs_url: null, api_key_url: null,
  supported_capabilities: ["embedding", "rerank", "decisions", "llm"],
}

export function savedMode(binding: CapabilityBinding | null): OverrideMode {
  if (binding === null) return "inherit"
  return isBindingActive(binding) ? "custom" : "off"
}

export function currentOverride(loaded: ProjectModelsConfig, edits: OverrideEdits, cap: ProjectModelCapability): OverrideDraft {
  const saved = loaded[cap]
  return edits[cap] ?? { mode: savedMode(saved), binding: saved ? draftFromBinding(saved) : null }
}

const EMPTY_BINDING: CapabilityBinding = {
  enabled: false, deployment_mode: "custom", provider_preset: "custom", backend: "none", base_url: null, model: null, dimensions: null,
  timeout_ms: 5000, api_key_configured: false, api_key_hint: null, vault_slot: null, vault_origin: null,
}

/** The system binding as a starting point for a new project override (its stored key stays with the system). */
function seedDraft(loaded: ProjectModelsConfig, cap: ProjectModelCapability, presets: readonly ModelProviderPreset[]): BindingDraft {
  const base = loaded.system_defaults?.[cap]
  const draft = base ? draftFromBinding(base) : draftFromBinding(EMPTY_BINDING)
  const enabled = applyEnabled(draft, true, presets, cap)
  const hasMode = presets.some((p) => p.deployment_mode === enabled.deployment_mode && p.supported_capabilities.includes(cap))
  return hasMode ? enabled : { ...enabled, deployment_mode: "custom", provider_preset: "custom" }
}

export function switchMode(ctx: { current: OverrideDraft; mode: OverrideMode; loaded: ProjectModelsConfig; cap: ProjectModelCapability; presets: readonly ModelProviderPreset[] }): OverrideDraft {
  const { current, mode, loaded, cap, presets } = ctx
  // Inherit -> Off without an override writes a clean disabled binding, never a seeded provider or URL.
  if (mode === "inherit" || (mode === "off" && current.binding === null)) return { mode, binding: current.binding }
  const binding = current.binding ?? seedDraft(loaded, cap, presets)
  return { mode, binding: applyEnabled(binding, mode === "custom", presets, cap) }
}

export function overrideErrors(override: OverrideDraft, cap: ProjectModelCapability): BindingErrors {
  return override.mode === "custom" && override.binding ? validateDraft(override.binding, cap) : {}
}

/** Changes of one override against what is saved: a mode switch counts once, field edits count per field. */
export function overrideChanges(loaded: ProjectModelsConfig, override: OverrideDraft, cap: ProjectModelCapability): number {
  const saved = loaded[cap], before = savedMode(saved)
  if (override.mode === "inherit") return before === "inherit" ? 0 : 1
  if (override.mode !== before || !override.binding) return 1
  return override.mode === "custom" ? countDraftChanges(saved, override.binding, cap) : 0
}

export function buildProjectModelsUpdate(loaded: ProjectModelsConfig, overrides: Record<ProjectModelCapability, OverrideDraft>): ProjectModelsConfigUpdate {
  const update: ProjectModelsConfigUpdate = { expected_revision: loaded.revision }
  for (const cap of PROJECT_MODEL_CAPABILITIES) {
    const override = overrides[cap]
    if (overrideChanges(loaded, override, cap) === 0) continue
    if (override.mode === "inherit") {
      update[cap] = null
    } else if (override.mode === "off") {
      const saved = loaded[cap]
      const offDraft = saved ? { ...draftFromBinding(saved), enabled: false } : draftFromBinding(EMPTY_BINDING)
      update[cap] = toBindingUpdate(offDraft, cap)
    } else {
      update[cap] = toBindingUpdate(override.binding ?? draftFromBinding(EMPTY_BINDING), cap)
    }
  }
  return update
}

/** Every typed key, so client-side messages never echo one back. */
export const typedOverrideKeys = (edits: OverrideEdits): string[] => PROJECT_MODEL_CAPABILITIES.map((cap) => edits[cap]?.binding?.api_key ?? "")
