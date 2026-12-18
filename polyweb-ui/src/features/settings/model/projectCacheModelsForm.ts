/** Pure option lists, validation, diffing, and request builders for project cache model overrides. */
import {
  CLASSIFIER_BACKENDS, PROJECT_CACHE_MODEL_SLOTS, RERANK_BACKEND_OPTIONS, RERANK_BACKENDS,
  classifierBackendLabel, classifierOptions, rerankBackendLabel,
  type ClassifierBackendKind, type ProjectCacheModelOverrides, type ProjectCacheModelProbeRequest, type ProjectCacheModelSlot,
  type ProjectCacheModelsResponse, type ProjectCacheModelsSystemDefaults, type ProjectCacheModelsUpdate, type RerankBackendKind,
} from "@/domains/cache"
import { ENDPOINT_URL_ERROR, isValidEndpointUrl } from "@/shared/lib/endpointUrl"
import type { SelectOption } from "@/shared/ui/select"

/** Select value that maps to a null backend: the project inherits the system model. */
export const INHERIT = "inherit"

export interface ModelSecretDrafts { values: Record<ProjectCacheModelSlot, string>; clear: Record<ProjectCacheModelSlot, boolean> }
export const EMPTY_MODEL_SECRETS: ModelSecretDrafts = { values: { rerank: "", classifier: "" }, clear: { rerank: false, classifier: false } }
export type ModelFieldErrors = Partial<Record<`${ProjectCacheModelSlot}_base_url`, string>>

export const rerankProviderOptions = (defaults: ProjectCacheModelsSystemDefaults): SelectOption[] => [
  { value: INHERIT, label: `Inherit system (${rerankBackendLabel(defaults.rerank_backend)})`, description: "Follow the system reranker" },
  ...RERANK_BACKEND_OPTIONS,
]
export const classifierProviderOptions = (defaults: ProjectCacheModelsSystemDefaults, current: ClassifierBackendKind | null): SelectOption[] => [
  { value: INHERIT, label: `Inherit system (${classifierBackendLabel(defaults.classifier_backend)})`, description: "Follow the system classifier" },
  ...classifierOptions(current),
]
const pick = <T extends string>(allowed: readonly T[], value: string): T | null | undefined =>
  value === INHERIT ? null : allowed.find((item) => item === value)
/** The backend a provider select value stands for: null for inherit, undefined for an unknown value. */
export const pickRerankBackend = (value: string): RerankBackendKind | null | undefined => pick(RERANK_BACKENDS, value)
export const pickClassifierBackend = (value: string): ClassifierBackendKind | null | undefined => pick(CLASSIFIER_BACKENDS, value)

/** Whether the slot overrides the system with an HTTP endpoint (URL, model, key, probe apply). */
export function usesEndpoint(config: ProjectCacheModelOverrides, slot: ProjectCacheModelSlot): boolean {
  if (slot === "rerank") return config.rerank_backend !== null && config.rerank_backend !== "none"
  return config.classifier_backend === "systemone_http"
}

/** "OpenAI-compatible · mongodb/rerank-3-lite", "Disabled", or "Heuristic". */
export function systemDefaultSummary(defaults: ProjectCacheModelsSystemDefaults, slot: ProjectCacheModelSlot): string {
  const backend = slot === "rerank" ? defaults.rerank_backend : defaults.classifier_backend
  const label = slot === "rerank" ? rerankBackendLabel(defaults.rerank_backend) : classifierBackendLabel(defaults.classifier_backend)
  const hasEndpoint = backend !== "none" && backend !== "heuristic" && backend !== "systemone_mock"
  const model = slot === "rerank" ? defaults.rerank_model : defaults.classifier_model
  return hasEndpoint && model ? `${label} · ${model}` : label
}

/** The overrides as saved: an inherited, disabled, or heuristic slot carries no URL or model. */
export function normalizeOverrides(config: ProjectCacheModelOverrides): ProjectCacheModelOverrides {
  const rerank = usesEndpoint(config, "rerank"), classifier = usesEndpoint(config, "classifier")
  const clean = (value: string | null, keep: boolean) => (keep ? value?.trim() || null : null)
  return {
    rerank_backend: config.rerank_backend, rerank_base_url: clean(config.rerank_base_url, rerank), rerank_model: clean(config.rerank_model, rerank),
    classifier_backend: config.classifier_backend, classifier_base_url: clean(config.classifier_base_url, classifier), classifier_model: clean(config.classifier_model, classifier),
  }
}

export function validateOverrides(config: ProjectCacheModelOverrides): ModelFieldErrors {
  const errors: ModelFieldErrors = {}
  for (const slot of PROJECT_CACHE_MODEL_SLOTS) {
    if (usesEndpoint(config, slot) && !isValidEndpointUrl(config[`${slot}_base_url`])) errors[`${slot}_base_url`] = ENDPOINT_URL_ERROR
  }
  return errors
}

const DEFAULT_CLASSIFIER_URL = "https://openrouter.ai"

function endpointOrigin(config: ProjectCacheModelOverrides, slot: ProjectCacheModelSlot): string | null {
  if (!usesEndpoint(config, slot)) return null
  const raw = config[`${slot}_base_url`]?.trim() || (slot === "classifier" ? DEFAULT_CLASSIFIER_URL : "")
  if (!raw) return null
  try {
    const url = new URL(raw)
    return url.protocol === "http:" || url.protocol === "https:" ? url.origin.toLowerCase() : null
  } catch {
    return null
  }
}

/** Clear typed keys when switching provider/origin or leaving endpoint mode, avoiding cross-provider sends and phantom dirty state. */
export function reconcileDraftSecrets(
  prev: ProjectCacheModelOverrides,
  next: ProjectCacheModelOverrides,
  secrets: ModelSecretDrafts
): ModelSecretDrafts {
  const values = { ...secrets.values }
  const clear = { ...secrets.clear }
  for (const slot of PROJECT_CACHE_MODEL_SLOTS) {
    if (!usesEndpoint(next, slot)) {
      values[slot] = ""
      clear[slot] = false
      continue
    }
    const prevOrigin = endpointOrigin(prev, slot)
    const nextOrigin = endpointOrigin(next, slot)
    if (prev[`${slot}_backend`] !== next[`${slot}_backend`] || (prevOrigin !== null && nextOrigin !== prevOrigin)) {
      values[slot] = ""
      clear[slot] = false
    }
  }
  return { values, clear }
}

const secretChanged = (draft: ProjectCacheModelOverrides, secrets: ModelSecretDrafts, slot: ProjectCacheModelSlot, canManageKeys: boolean): boolean =>
  canManageKeys && usesEndpoint(draft, slot) && (secrets.clear[slot] || secrets.values[slot].trim().length > 0)

export function countModelChanges(saved: ProjectCacheModelOverrides, draft: ProjectCacheModelOverrides, secrets: ModelSecretDrafts, canManageKeys: boolean): number {
  const next = normalizeOverrides(draft), base = normalizeOverrides(saved)
  const fields = (Object.keys(base) as Array<keyof ProjectCacheModelOverrides>).filter((k) => next[k] !== base[k]).length
  return fields + PROJECT_CACHE_MODEL_SLOTS.filter((slot) => secretChanged(draft, secrets, slot, canManageKeys)).length
}

/** A new key goes out only for an active endpoint, never while clearing, and never without key permission. */
const keyToSend = (draft: ProjectCacheModelOverrides, secrets: ModelSecretDrafts, slot: ProjectCacheModelSlot, canManageKeys: boolean): string | null => {
  const value = secrets.values[slot].trim()
  return canManageKeys && !secrets.clear[slot] && value && usesEndpoint(draft, slot) ? value : null
}

export function buildModelsUpdate(
  loaded: ProjectCacheModelsResponse, draft: ProjectCacheModelOverrides, secrets: ModelSecretDrafts, canManageKeys: boolean
): ProjectCacheModelsUpdate {
  const update: ProjectCacheModelsUpdate = { expected_revision: loaded.revision, config: normalizeOverrides(draft) }
  if (!canManageKeys) return update
  for (const slot of PROJECT_CACHE_MODEL_SLOTS) {
    const key = keyToSend(draft, secrets, slot, canManageKeys)
    if (key !== null) update[`${slot}_api_key`] = key
  }
  return { ...update, clear_rerank_api_key: secrets.clear.rerank, clear_classifier_api_key: secrets.clear.classifier }
}

export function buildModelProbe(
  slot: ProjectCacheModelSlot, draft: ProjectCacheModelOverrides, secrets: ModelSecretDrafts, canManageKeys: boolean
): ProjectCacheModelProbeRequest {
  const config = normalizeOverrides(draft), key = keyToSend(draft, secrets, slot, canManageKeys)
  const probe: ProjectCacheModelProbeRequest = slot === "rerank"
    ? { target: "rerank", rerank_backend: config.rerank_backend, rerank_base_url: config.rerank_base_url, rerank_model: config.rerank_model }
    : { target: "classifier", classifier_backend: config.classifier_backend, classifier_base_url: config.classifier_base_url, classifier_model: config.classifier_model }
  if (key !== null) probe[`${slot}_api_key`] = key
  return probe
}

/** Every typed key, so client-side messages never echo one back. */
export const draftSecrets = (secrets: ModelSecretDrafts): string[] => PROJECT_CACHE_MODEL_SLOTS.map((slot) => secrets.values[slot])
