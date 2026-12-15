/**
 * Client view of the editable settings fields: label, control kind, bounds
 * and option labels. System-only fields (section `safety_limits`) have no
 * entry and are never shown as editable rows.
 */
import type { SettingsValue } from "./settings"

export interface EnumOption {
  value: string
  label: string
  description?: string
}

export interface StringPresetOption {
  value: string
  label: string
  description?: string
}

export type FieldControl =
  | { kind: "enum"; options: readonly EnumOption[] }
  | { kind: "boolean" }
  | { kind: "number"; integer: boolean; min: number; max: number; step: number; suffix?: string }
  | {
      kind: "string"
      minLength: number
      maxLength: number
      presets?: readonly StringPresetOption[]
      placeholder?: string
      mono?: boolean
    }

export interface FieldSpec {
  label: string
  description?: string
  control: FieldControl
}

const int = (min: number, max: number): FieldControl => ({
  kind: "number",
  integer: true,
  min,
  max,
  step: 1,
})

const decimal = (min: number, max: number, step = 0.01): FieldControl => ({ kind: "number", integer: false, min, max, step })

export const DETAIL_OPTIONS: readonly EnumOption[] = [
  { value: "metadata", label: "Metadata only" },
  { value: "full", label: "Full requests" },
]

const CACHE_SCOPE_OPTIONS: readonly EnumOption[] = [
  { value: "project", label: "Project only", description: "Isolated to this project" },
  { value: "project_private_write", label: "Shared read, private write", description: "Reads account cache, writes privately" },
  { value: "account", label: "Account shared", description: "Shared across projects in this account" },
]

export const SERPER_INTENT_MODEL_PRESETS: readonly StringPresetOption[] = [
  {
    value: "typesafe/jev-1.14",
    label: "TypeSafe Jev 1.14 (default)",
    description: "typesafe/jev-1.14",
  },
  {
    value: "~typesafe/jev-latest",
    label: "TypeSafe Jev Latest",
    description: "~typesafe/jev-latest",
  },
]

/** Editable fields by catalog id, in catalog order. */
export const FIELD_SPECS: Readonly<Record<string, FieldSpec>> = {
  "routing.fallback_policy": {
    label: "Fallback policy",
    control: {
      kind: "enum",
      options: [
        { value: "chained", label: "Chained" },
        { value: "first_only", label: "First only" },
      ],
    },
  },
  "routing.max_attempts": { label: "Max attempts", control: int(1, 10) },
  "execution.cache_enabled": { label: "Cache", description: "Reuse cached search and fetch responses for this project", control: { kind: "boolean" } },
  "execution.default_timeout_seconds": {
    label: "Timeout (seconds)",
    control: { kind: "number", integer: false, min: 1, max: 300, step: 1 },
  },
  "execution.max_fanout_concurrency": { label: "Fan-out concurrency", control: int(1, 20) },
  "execution.cache_ttl_seconds": { label: "Cache lifetime (seconds)", description: "Default search cache lifetime (0 disables search caching)", control: int(0, 86400) },
  "execution.fetch_cache_ttl_seconds": { label: "Fetch cache lifetime (seconds)", description: "Canonical URL document cache lifetime (0 disables fetch caching)", control: int(0, 86400) },
  "execution.cache_scope": { label: "Cache scope", description: "How cached entries are shared across projects in this account", control: { kind: "enum", options: CACHE_SCOPE_OPTIONS } },
  "execution.cache_semantic_enabled": { label: "Semantic and hybrid matching", description: "Reuse cached search results for paraphrased queries", control: { kind: "boolean" } },
  "execution.cache_similarity_threshold": { label: "Similarity threshold", description: "Minimum vector similarity score to consider a cached match", control: decimal(0.5, 0.99) },
  "execution.cache_fast_accept_threshold": { label: "Fast-accept threshold", description: "Similarity score at or above which matches skip reranker checks", control: decimal(0.8, 1.0) },
  "execution.cache_rerank_verify": { label: "Verify gray-zone matches", description: "Confirm matches between similarity and fast-accept with the reranker", control: { kind: "boolean" } },
  "execution.cache_rerank_threshold": { label: "Reranker threshold", description: "Minimum reranker equivalence score required for a gray-zone hit", control: decimal(0.5, 0.99) },
  "execution.cache_ttl_dynamic_seconds": { label: "Dynamic query lifetime (seconds)", description: "Upper cap for fast-changing queries such as news or pricing", control: int(0, 86400) },
  "execution.cache_ttl_evergreen_seconds": { label: "Evergreen query lifetime (seconds)", description: "Lifetime for stable reference queries such as docs or RFCs", control: int(0, 2592000) },
  "execution.serper_intent_routing_enabled": {
    label: "Enable search intent routing",
    description: "Classify Serper queries without an explicit search type into Google verticals",
    control: { kind: "boolean" },
  },
  "execution.serper_intent_base_url": {
    label: "Search intent endpoint URL",
    description: "SystemOne classifier endpoint URL for Serper search intent routing",
    control: { kind: "string", minLength: 1, maxLength: 2048, placeholder: "https://openrouter.ai", mono: true },
  },
  "execution.serper_intent_model": {
    label: "SystemOne model",
    description: "Dedicated SystemOne model for search intent, separate from caching",
    control: {
      kind: "string",
      minLength: 1,
      maxLength: 128,
      presets: SERPER_INTENT_MODEL_PRESETS,
      placeholder: "e.g. typesafe/jev-1.14",
      mono: true,
    },
  },
  "execution.serper_intent_min_confidence": {
    label: "Minimum confidence",
    description: "Minimum score (0.0–1.0) required to route away from default web search",
    control: { kind: "number", integer: false, min: 0, max: 1, step: 0.05 },
  },
  "execution.serper_intent_timeout_ms": {
    label: "Classifier timeout",
    description: "Fail-open time budget before falling back to default web search",
    control: { kind: "number", integer: true, min: 100, max: 5000, step: 50, suffix: "ms" },
  },
  "trace.detail": { label: "Payload detail", control: { kind: "enum", options: DETAIL_OPTIONS } },
  "trace.retention_days": { label: "Retention", control: int(1, 365) },
}

/** Label of one field id, else the id itself. */
export function fieldLabel(fieldId: string): string {
  return FIELD_SPECS[fieldId]?.label ?? fieldId
}

function enumLabel(fieldId: string, value: string): string {
  const control = FIELD_SPECS[fieldId]?.control
  if (control?.kind !== "enum") return value
  return control.options.find((option) => option.value === value)?.label ?? value
}

function formatNumberValue(fieldId: string, value: number): string {
  const control = FIELD_SPECS[fieldId]?.control
  if (control?.kind === "number" && control.suffix !== undefined) {
    return `${value} ${control.suffix}`
  }
  return String(value)
}

/** Human text of one settings value. */
export function formatSettingsValue(fieldId: string, value: SettingsValue): string {
  if (value === null) return fieldId === "trace.retention_days" ? "Keep all traces" : "Inherited"
  if (typeof value === "boolean") return value ? "On" : "Off"
  if (typeof value === "number") return formatNumberValue(fieldId, value)
  if (typeof value === "string") return enumLabel(fieldId, value)
  return value.length === 0 ? "None" : value.join(", ")
}
