/**
 * Pure form model of the Search intent routing section: the editable values,
 * optional presets, validation, the revision-bound update body, the probe
 * body and the write-only key status. Every view value derives from the
 * loaded config plus the draft, so nothing is copied into state.
 */
import { DEFAULT_SERPER_INTENT_BASE_URL, SERPER_INTENT_LIMITS } from "@/domains/settings"
import type {
  SerperIntentConfig,
  SerperIntentConfigUpdate,
  SerperIntentTestRequest,
} from "@/domains/settings"

export interface IntentForm {
  enabled: boolean
  /** Project endpoint override; empty inherits the system or default endpoint. */
  baseUrl: string
  model: string
  minConfidence: string
  timeoutMs: string
  /** Write-only new key; never prefilled. */
  apiKey: string
  clearKey: boolean
}

export type IntentFieldKey = "baseUrl" | "model" | "minConfidence" | "timeoutMs" | "apiKey"
export type IntentErrors = Partial<Record<IntentFieldKey, string>>

export interface IntentPreset {
  id: string
  label: string
  baseUrl: string
  model: string
}

export const CUSTOM_PRESET_ID = "custom"

/** Optional templates: picking one fills the endpoint and model, never locks them. */
export const SERPER_INTENT_PRESETS: readonly IntentPreset[] = [
  { id: "openrouter-jev-1.14", label: "OpenRouter — TypeSafe Jev 1.14", baseUrl: "https://openrouter.ai", model: "typesafe/jev-1.14" },
  { id: "openrouter-jev-latest", label: "OpenRouter — TypeSafe Jev Latest", baseUrl: "https://openrouter.ai", model: "~typesafe/jev-latest" },
  { id: "local-systemone", label: "Local SystemOne HTTP", baseUrl: "http://localhost:8090", model: "typesafe/jev-1.14" },
]

const HTTP_URL_RE = /^https?:\/\/[^/\s?#\\@]+(?::\d+)?(?:\/[^\s?#\\]*)?$/i
const PRIVATE_HOST_RE = /^(localhost|127\.\d+\.\d+\.\d+|\[?::1\]?|10\.\d+\.\d+\.\d+|192\.168\.\d+\.\d+|172\.(1[6-9]|2\d|3[01])\.\d+\.\d+|[^.]+|.+\.(local|internal|lan))$/i
const MAX_MODEL_CHARS = 128

export const INTENT_MESSAGES = {
  url: "Enter an http or https URL without spaces, a query or a fragment",
  model: "Enter a model ID",
  confidence: "Enter a number from 0 to 1",
  timeout: "Enter a whole number from 100 to 5,000",
  apiKey: "Remove spaces and non-ASCII characters from the key",
} as const

/** The form as stored: the loaded config with an empty, write-only key. */
export function storedForm(config: SerperIntentConfig): IntentForm {
  return {
    enabled: config.enabled,
    baseUrl: config.baseUrlOverride ?? "",
    model: config.model,
    minConfidence: String(config.minConfidence),
    timeoutMs: String(config.timeoutMs),
    apiKey: "",
    clearKey: false,
  }
}

/** Endpoint used when the project sets none: the system's, else OpenRouter. */
export function inheritedBaseUrl(config: SerperIntentConfig): string {
  return config.systemBaseUrl ?? DEFAULT_SERPER_INTENT_BASE_URL
}

/** Endpoint the classifier would call with this form. */
export function effectiveBaseUrl(form: IntentForm, config: SerperIntentConfig): string {
  return form.baseUrl.trim() || inheritedBaseUrl(config)
}

function normalizedUrl(raw: string): string {
  return raw.trim().replace(/\/+$/, "").toLowerCase()
}

/** Canonical `scheme://host:port`, or `null` for an unparsable URL. */
export function originOf(raw: string): string | null {
  try {
    const url = new URL(raw.trim())
    const port = url.port || (url.protocol === "https:" ? "443" : "80")
    return `${url.protocol}//${url.hostname.toLowerCase()}:${port}`
  } catch {
    return null
  }
}

/** The preset whose endpoint and model the form matches, else `custom`. */
export function matchPresetId(form: IntentForm, config: SerperIntentConfig): string {
  const url = normalizedUrl(effectiveBaseUrl(form, config))
  const model = form.model.trim()
  const match = SERPER_INTENT_PRESETS.find((preset) => normalizedUrl(preset.baseUrl) === url && preset.model === model)
  return match?.id ?? CUSTOM_PRESET_ID
}

function parseNumber(text: string, integer: boolean, bounds: { min: number; max: number }): number | null {
  if (!text.trim()) return null
  const value = Number(text)
  if (!Number.isFinite(value) || (integer && !Number.isInteger(value))) return null
  return value >= bounds.min && value <= bounds.max ? value : null
}

export const parseConfidence = (text: string) => parseNumber(text, false, SERPER_INTENT_LIMITS.minConfidence)
export const parseTimeout = (text: string) => parseNumber(text, true, SERPER_INTENT_LIMITS.timeoutMs)

function keyError(raw: string): string | undefined {
  const key = raw.trim()
  return key && !/^[\x21-\x7e]+$/.test(key) ? INTENT_MESSAGES.apiKey : undefined
}

/** Field errors; a switched-off form checks nothing, since only the switch saves. */
export function validateIntentForm(form: IntentForm): IntentErrors {
  if (!form.enabled) return {}
  const url = form.baseUrl.trim()
  const model = form.model.trim()
  const errors: IntentErrors = {
    baseUrl: url && !HTTP_URL_RE.test(url) ? INTENT_MESSAGES.url : undefined,
    model: !model || model.length > MAX_MODEL_CHARS ? INTENT_MESSAGES.model : undefined,
    minConfidence: parseConfidence(form.minConfidence) === null ? INTENT_MESSAGES.confidence : undefined,
    timeoutMs: parseTimeout(form.timeoutMs) === null ? INTENT_MESSAGES.timeout : undefined,
    apiKey: keyError(form.apiKey),
  }
  return Object.fromEntries(Object.entries(errors).filter(([, message]) => message !== undefined))
}

function settingChanges(form: IntentForm, config: SerperIntentConfig): Partial<SerperIntentConfigUpdate> {
  const url = form.baseUrl.trim()
  const model = form.model.trim()
  const confidence = parseConfidence(form.minConfidence)
  const timeout = parseTimeout(form.timeoutMs)
  return {
    ...(url !== (config.baseUrlOverride ?? "") ? { base_url: url || null } : {}),
    ...(model && model !== config.model ? { model } : {}),
    ...(confidence !== null && confidence !== config.minConfidence ? { min_confidence: confidence } : {}),
    ...(timeout !== null && timeout !== config.timeoutMs ? { timeout_ms: timeout } : {}),
  }
}

function keyChanges(form: IntentForm, canManageKey: boolean): Partial<SerperIntentConfigUpdate> {
  if (!canManageKey) return {}
  if (form.clearKey) return { clear_api_key: true }
  const key = form.apiKey.trim()
  return key ? { api_key: key } : {}
}

/**
 * The changed fields only, at the expected revision, or `null` when nothing
 * changed. A switched-off form saves the switch alone.
 */
export function buildIntentUpdate(
  form: IntentForm,
  config: SerperIntentConfig,
  options: { canManageKey: boolean; expectedRevision: number }
): SerperIntentConfigUpdate | null {
  const changes: Partial<SerperIntentConfigUpdate> = {
    ...(form.enabled !== config.enabled ? { enabled: form.enabled } : {}),
    ...(form.enabled ? settingChanges(form, config) : {}),
    ...(form.enabled ? keyChanges(form, options.canManageKey) : {}),
  }
  if (Object.keys(changes).length === 0) return null
  return { expected_revision: options.expectedRevision, ...changes }
}

/** Probe the unsaved values; an invalid number falls back to the stored one. */
export function buildIntentProbe(form: IntentForm, config: SerperIntentConfig, canManageKey: boolean): SerperIntentTestRequest {
  const confidence = parseConfidence(form.minConfidence)
  const timeout = parseTimeout(form.timeoutMs)
  const key = form.apiKey.trim()
  return {
    base_url: effectiveBaseUrl(form, config),
    model: form.model.trim() || config.model,
    ...(confidence === null ? {} : { min_confidence: confidence }),
    ...(timeout === null ? {} : { timeout_ms: timeout }),
    ...(canManageKey && key && !form.clearKey ? { api_key: key } : {}),
  }
}

export type KeyStatus = { label: string; tone: "success" | "warning" | "neutral" } | null

function originChanged(form: IntentForm, config: SerperIntentConfig): boolean {
  return originOf(effectiveBaseUrl(form, config)) !== originOf(config.effectiveBaseUrl)
}

/** The vault tag: a pending clear first, then the project key, then the system key. */
export function intentKeyStatus(form: IntentForm, config: SerperIntentConfig): KeyStatus {
  const moved = originChanged(form, config)
  if (config.apiKeyConfigured && (form.clearKey || (moved && !form.apiKey.trim()))) {
    return { label: "Will clear on save", tone: "warning" }
  }
  if (config.apiKeyConfigured && !moved) return { label: "Stored in vault", tone: "success" }
  const usesSystemOrigin = originOf(effectiveBaseUrl(form, config)) === originOf(inheritedBaseUrl(config))
  if (config.systemApiKeyConfigured && usesSystemOrigin) return { label: "System key available", tone: "neutral" }
  return null
}

function isLocalEndpoint(raw: string): boolean {
  try {
    return PRIVATE_HOST_RE.test(new URL(raw.trim()).hostname)
  } catch {
    return false
  }
}

/** One line under the key: why it is locked, what a move does, or cloud vs local. */
export function intentKeyHint(form: IntentForm, config: SerperIntentConfig, canManageKey: boolean): string {
  if (!canManageKey) return "Changing this key needs permission to manage private credentials"
  if (config.apiKeyConfigured && !form.clearKey && originChanged(form, config) && !form.apiKey.trim()) {
    return "A different endpoint host clears the stored key unless you enter a new one"
  }
  if (isLocalEndpoint(effectiveBaseUrl(form, config))) {
    return "Local SystemOne endpoints usually run keyless. Leave empty unless yours needs one"
  }
  return "Cloud endpoints such as OpenRouter need a key. It is stored encrypted and never shown again"
}
