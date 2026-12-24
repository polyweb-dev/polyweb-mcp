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

export type FieldControl =
  | { kind: "enum"; options: readonly EnumOption[] }
  | { kind: "boolean" }
  | { kind: "number"; integer: boolean; min: number; max: number; step: number }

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
  "execution.scrapecreators_max_credits_per_call": {
    label: "Max credits per call",
    description: "Maximum ScrapeCreators credits a single call may reserve (1–100; never unbounded)",
    control: int(1, 100),
  },
  "execution.scrapecreators_multi_credit_enabled": {
    label: "Multi-credit operations",
    description: "Allow ScrapeCreators routes and options costing more than 1 credit (requires max credits ≥ 2)",
    control: { kind: "boolean" },
  },
  "execution.scrapecreators_paid_transcript_enabled": {
    label: "Paid AI transcription",
    description: "Allow paid AI ScrapeCreators transcription routes (requires multi-credit enabled and max credits ≥ 10)",
    control: { kind: "boolean" },
  },
  "execution.scrapecreators_upstream_cache_enabled": {
    label: "ScrapeCreators upstream cache reads",
    description: "Opt in to ScrapeCreators upstream cache_max_age freshness buckets on supported Fetch routes",
    control: { kind: "boolean" },
  },
  "execution.scrapecreators_fetch_cache_ttl_seconds": {
    label: "ScrapeCreators fetch cache lifetime (seconds)",
    description: "Extended Fetch cache TTL ceiling (0–30 days) for ScrapeCreators routes only",
    control: int(0, 2592000),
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

/** Human text of one settings value. */
export function formatSettingsValue(fieldId: string, value: SettingsValue): string {
  if (value === null) return fieldId === "trace.retention_days" ? "Keep all traces" : "Inherited"
  if (typeof value === "boolean") return value ? "On" : "Off"
  if (typeof value === "number") return String(value)
  if (typeof value === "string") return enumLabel(fieldId, value)
  return value.length === 0 ? "None" : value.join(", ")
}
