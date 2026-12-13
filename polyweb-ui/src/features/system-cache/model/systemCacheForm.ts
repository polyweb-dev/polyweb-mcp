/** Pure catalogs, validation, diff counting, and update builder for System > Cache. */
import {
  CACHE_VAULT_SLOTS,
  type CacheApiKeyFields, type CacheSystemConfigResponse, type CacheSystemConfigUpdate,
  type CacheVaultSlot, type ClassifierBackendKind, type SystemCacheConfig,
} from "@/domains/cache/model/systemCacheTypes"
import type { SelectOption } from "@/shared/ui/select"

export const DIM_MIN = 64
export const DIM_MAX = 4096
const QDRANT_COLLECTION_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/
const HTTP_URL_RE = /^https?:\/\/[^/\s?#\\@]+(?::\d+)?(?:\/[^\s?#\\]*)?$/i
const URL_ERROR = "Enter a valid http or https URL without query or spaces"

const toOptions = (rows: ReadonlyArray<readonly [string, string, string?]>): SelectOption[] =>
  rows.map(([value, label, description]) => (description ? { value, label, description } : { value, label }))

export const BACKEND_OPTIONS = toOptions([
  ["sqlite", "SQLite", "Embedded local vector and keyword store"],
  ["qdrant", "Qdrant", "External vector database over HTTP"],
])
export const RETRIEVAL_MODE_OPTIONS = toOptions([
  ["exact_only", "Exact only", "Hash and URL matching only"],
  ["bm25", "Keyword (BM25)", "Lexical FTS5 matching"],
  ["dense", "Dense", "Embedding similarity and rerank"],
  ["hybrid", "Hybrid", "Dense and keyword fused via RRF"],
])
export const EMBEDDING_BACKEND_OPTIONS = toOptions([
  ["none", "Disabled"],
  ["tei", "TEI", "Self-hosted Hugging Face /embed service"],
  ["openai_compat", "OpenAI-compatible", "/v1/embeddings HTTP endpoint"],
  ["fastembed", "FastEmbed", "Local in-process CPU runtime"],
])
export const RERANK_BACKEND_OPTIONS = toOptions([
  ["none", "Disabled"],
  ["tei", "TEI", "Hugging Face /rerank endpoint"],
  ["cohere_v2", "Cohere v2", "/v2/rerank cross-encoder endpoint"],
])
const BASE_CLASSIFIER_OPTIONS = toOptions([
  ["heuristic", "Heuristic", "Built-in deterministic volatility rules"],
  ["systemone_http", "SystemOne HTTP", "External volatility classifier endpoint"],
])
export const classifierOptions = (current: ClassifierBackendKind): SelectOption[] =>
  current === "systemone_mock"
    ? [...BASE_CLASSIFIER_OPTIONS, { value: "systemone_mock", label: "SystemOne Mock", description: "Legacy mock; falls back to heuristic" }]
    : BASE_CLASSIFIER_OPTIONS

export interface SecretDrafts { values: Record<CacheVaultSlot, string>; clear: Record<CacheVaultSlot, boolean> }
export const EMPTY_SECRET_DRAFTS: SecretDrafts = {
  values: { qdrant: "", embedding: "", rerank: "", classifier: "" },
  clear: { qdrant: false, embedding: false, rerank: false, classifier: false },
}
export type InfraErrorField =
  | "qdrant_collection" | "qdrant_url" | "embedding_base_url" | "embedding_dimensions" | "rerank_base_url" | "classifier_base_url"

export const pickEnum = <T extends string>(allowed: readonly T[], value: string): T | null => allowed.find((item) => item === value) ?? null
export const isValidQdrantCollection = (name: string): boolean => QDRANT_COLLECTION_RE.test(name.trim()) && !name.includes("..")
export const isValidEndpointUrl = (raw: string | null): boolean => !raw?.trim() || HTTP_URL_RE.test(raw.trim())
export function parseDimensions(raw: string): number | null {
  const num = raw.trim() ? Number(raw) : Number.NaN
  return Number.isInteger(num) && num >= DIM_MIN && num <= DIM_MAX ? num : null
}

export function validateDraftErrors(config: SystemCacheConfig, dimensionsText: string | null): Partial<Record<InfraErrorField, string>> {
  const errors: Partial<Record<InfraErrorField, string>> = {}
  if (config.backend === "qdrant" && !isValidQdrantCollection(config.qdrant_collection)) {
    errors.qdrant_collection = "Use 1–128 letters, digits, dots, hyphens, or underscores without '..'"
  }
  if (config.embedding_backend !== "none" && dimensionsText !== null && parseDimensions(dimensionsText) === null) {
    errors.embedding_dimensions = `Enter a whole number from ${DIM_MIN} to ${DIM_MAX.toLocaleString()}`
  }
  const urlRules: Array<[boolean, InfraErrorField, string | null]> = [
    [config.backend === "qdrant", "qdrant_url", config.qdrant_url],
    [config.embedding_backend === "tei" || config.embedding_backend === "openai_compat", "embedding_base_url", config.embedding_base_url],
    [config.rerank_backend !== "none", "rerank_base_url", config.rerank_base_url],
    [config.classifier_backend === "systemone_http", "classifier_base_url", config.classifier_base_url],
  ]
  for (const [active, field, value] of urlRules) if (active && !isValidEndpointUrl(value)) errors[field] = URL_ERROR
  return errors
}

export const countConfigChanges = (saved: SystemCacheConfig, draft: SystemCacheConfig, secrets: SecretDrafts): number =>
  (Object.keys(saved) as Array<keyof SystemCacheConfig>).filter((k) => draft[k] !== saved[k]).length +
  CACHE_VAULT_SLOTS.filter((slot) => secrets.clear[slot] || secrets.values[slot].trim().length > 0).length
export const willResetVectorNamespace = (saved: SystemCacheConfig, draft: SystemCacheConfig): boolean =>
  !(saved.embedding_backend === "none" && draft.embedding_backend === "none") &&
  (saved.embedding_backend !== draft.embedding_backend || (saved.embedding_model ?? "") !== (draft.embedding_model ?? "") || saved.embedding_dimensions !== draft.embedding_dimensions)

export function buildSystemConfigUpdate(loaded: CacheSystemConfigResponse, draft: SystemCacheConfig, secrets: SecretDrafts): CacheSystemConfigUpdate {
  const trimmed = draft.qdrant_collection.trim()
  const qdrantCollection = draft.backend === "sqlite" && !isValidQdrantCollection(trimmed) ? loaded.config.qdrant_collection.trim() : trimmed
  const keys: CacheApiKeyFields = {}
  for (const slot of CACHE_VAULT_SLOTS) if (!secrets.clear[slot] && secrets.values[slot].trim()) keys[`${slot}_api_key`] = secrets.values[slot].trim()
  return {
    expected_revision: loaded.revision, config: { ...draft, qdrant_collection: qdrantCollection }, ...keys,
    clear_qdrant_api_key: secrets.clear.qdrant, clear_embedding_api_key: secrets.clear.embedding,
    clear_rerank_api_key: secrets.clear.rerank, clear_classifier_api_key: secrets.clear.classifier,
  }
}
