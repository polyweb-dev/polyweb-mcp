/** Pure catalogs, validation, diff counting, and update builder for System > Cache. */
import {
  CACHE_VAULT_SLOTS,
  CACHE_TEST_TARGETS, type CacheApiKeyFields, type CacheConnectionTestRequest, type CacheSystemConfigResponse,
  type CacheSystemConfigUpdate, type CacheTestTarget, type CacheVaultSlot, type ClassifierBackendKind, type SystemCacheConfig,
} from "@/domains/cache"
import type { SelectOption } from "@/shared/ui/select"

const BYTES_PER_MB = 1_048_576
const QDRANT_COLLECTION_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/
const HTTP_URL_RE = /^https?:\/\/[^/\s?#\\@]+(?::\d+)?(?:\/[^\s?#\\]*)?$/i
const URL_ERROR = "Enter a valid http or https URL without query or spaces"

export const ADVANCED_NUMERIC_KEYS = ["lookup_timeout_ms", "max_cache_bytes", "max_entries", "cleanup_interval_seconds"] as const
export type NumericFieldKey = "embedding_dimensions" | (typeof ADVANCED_NUMERIC_KEYS)[number]
export interface NumericFieldSpec { id: string; label: string; hint?: string; min: number; max: number; scale: number }
export const NUMERIC_SPECS: Record<NumericFieldKey, NumericFieldSpec> = {
  embedding_dimensions: { id: "cache-embedding-dims", label: "Dimensions", min: 64, max: 4096, scale: 1 },
  lookup_timeout_ms: { id: "cache-lookup-timeout", label: "Lookup timeout (ms)", hint: "20–5,000 ms fail-open lookup budget", min: 20, max: 5000, scale: 1 },
  max_cache_bytes: { id: "cache-max-size-mb", label: "Max cache size (MB)", hint: "1–102,400 MB before capacity eviction", min: 1, max: 102_400, scale: BYTES_PER_MB },
  max_entries: { id: "cache-max-entries", label: "Max cached entries", hint: "100–10,000,000 entries before eviction", min: 100, max: 10_000_000, scale: 1 },
  cleanup_interval_seconds: { id: "cache-cleanup-interval", label: "Cleanup interval (s)", hint: "10–86,400 seconds between expired sweeps", min: 10, max: 86_400, scale: 1 },
}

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
  ["openai_compat", "OpenAI-compatible", "/v1/rerank HTTP endpoint"],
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

/** An optional template: applying it pre-fills fields that stay freely editable afterwards. */
export interface CachePreset<TPatch> { id: string; label: string; description: string; patch: TPatch }
type ClassifierPatch = Pick<SystemCacheConfig, "classifier_backend" | "classifier_base_url" | "classifier_model">
const OPENROUTER_URL = "https://openrouter.ai", JEV_MODEL = "typesafe/jev-1.14"
const systemOnePreset = (id: string, label: string, url: string, model: string): CachePreset<ClassifierPatch> =>
  ({ id, label, description: `${url} · ${model}`, patch: { classifier_backend: "systemone_http", classifier_base_url: url, classifier_model: model } })
export const CLASSIFIER_PRESETS: readonly CachePreset<ClassifierPatch>[] = [
  systemOnePreset("openrouter-jev-1.14", "OpenRouter — TypeSafe Jev 1.14", OPENROUTER_URL, JEV_MODEL),
  systemOnePreset("openrouter-jev-latest", "OpenRouter — TypeSafe Jev Latest", OPENROUTER_URL, "~typesafe/jev-latest"),
  { ...systemOnePreset("local-systemone", "Local SystemOne HTTP", "http://localhost:8090", JEV_MODEL), description: "http://localhost:8090 · keyless" },
]
// Blank values fall back to the server defaults, so they match the OpenRouter Jev 1.14 preset.
const classifierKey = (url: string | null, model: string | null) => `${(url?.trim() || OPENROUTER_URL).replace(/\/+$/, "")} ${model?.trim() || JEV_MODEL}`
/** The preset the draft classifier endpoint matches, or null for a custom endpoint. */
export const matchClassifierPreset = (c: SystemCacheConfig): string | null =>
  c.classifier_backend !== "systemone_http" ? null
    : CLASSIFIER_PRESETS.find((p) => classifierKey(p.patch.classifier_base_url, p.patch.classifier_model) === classifierKey(c.classifier_base_url, c.classifier_model))?.id ?? null

type EmbeddingPatch = Pick<SystemCacheConfig, "embedding_backend" | "embedding_base_url" | "embedding_model" | "embedding_dimensions">
type RerankPatch = Pick<SystemCacheConfig, "rerank_backend" | "rerank_base_url" | "rerank_model">
const ORAI_V1 = "https://openrouter.ai/api/v1", JINA_SMALL = "jinaai/jina-embeddings-v2-small-en"
const embedPreset = (id: string, label: string, description: string, p: [EmbeddingPatch["embedding_backend"], string | null, string, number]): CachePreset<EmbeddingPatch> =>
  ({ id, label, description, patch: { embedding_backend: p[0], embedding_base_url: p[1], embedding_model: p[2], embedding_dimensions: p[3] } })
export const EMBEDDING_PRESETS: readonly CachePreset<EmbeddingPatch>[] = [
  embedPreset("openrouter-bge-m3-512", "OpenRouter — BGE-M3 (512d MRL)", `${ORAI_V1} · baai/bge-m3 · 512d`, ["openai_compat", ORAI_V1, "baai/bge-m3", 512]),
  embedPreset("openrouter-bge-m3-1024", "OpenRouter — BGE-M3 (1024d)", `${ORAI_V1} · baai/bge-m3 · 1024d`, ["openai_compat", ORAI_V1, "baai/bge-m3", 1024]),
  embedPreset("openai-text-embedding-3-small", "OpenAI — text-embedding-3-small", "https://api.openai.com/v1 · text-embedding-3-small · 512d", ["openai_compat", "https://api.openai.com/v1", "text-embedding-3-small", 512]),
  embedPreset("local-tei-jina-small", "Local TEI — Jina v2 Small", "http://localhost:8081 · 512d · keyless", ["tei", "http://localhost:8081", JINA_SMALL, 512]),
  embedPreset("local-openai-embed", "Local OpenAI-compatible", "http://localhost:8081/v1 · 512d · keyless", ["openai_compat", "http://localhost:8081/v1", JINA_SMALL, 512]),
  embedPreset("local-fastembed", "Local FastEmbed (CPU)", "in-process · BAAI/bge-small-en-v1.5 · 384d", ["fastembed", null, "BAAI/bge-small-en-v1.5", 384]),
]
const rerankPreset = (id: string, label: string, description: string, p: [RerankPatch["rerank_backend"], string, string]): CachePreset<RerankPatch> =>
  ({ id, label, description, patch: { rerank_backend: p[0], rerank_base_url: p[1], rerank_model: p[2] } })
export const RERANK_PRESETS: readonly CachePreset<RerankPatch>[] = [
  rerankPreset("openrouter-rerank-3-lite", "OpenRouter — MongoDB Rerank 3 Lite", `${ORAI_V1} · mongodb/rerank-3-lite`, ["openai_compat", ORAI_V1, "mongodb/rerank-3-lite"]),
  rerankPreset("local-tei-minilm", "Local TEI — MS MARCO MiniLM", "http://localhost:8082 · cross-encoder · keyless", ["tei", "http://localhost:8082", "cross-encoder/ms-marco-MiniLM-L6-v2"]),
  rerankPreset("local-openai-rerank", "Local OpenAI-compatible", "http://localhost:8082/v1 · keyless", ["openai_compat", "http://localhost:8082/v1", "BAAI/bge-reranker-v2-m3"]),
  rerankPreset("cohere-rerank-v3.5", "Cohere — Rerank v3.5", "https://api.cohere.com · rerank-v3.5", ["cohere_v2", "https://api.cohere.com", "rerank-v3.5"]),
]
// A null preset value (FastEmbed's URL) is ignored; URLs compare without trailing slashes, other strings trimmed.
const presetValueMatches = (key: string, want: unknown, have: unknown): boolean =>
  want === null || (typeof want === "string" && typeof have === "string" ? (key.endsWith("_url") ? have.trim().replace(/\/+$/, "") : have.trim()) === want : want === have)
const findPreset = <T extends object>(presets: readonly CachePreset<T>[], c: SystemCacheConfig): string | null =>
  presets.find((p) => Object.entries(p.patch).every(([k, v]) => presetValueMatches(k, v, c[k as keyof SystemCacheConfig])))?.id ?? null
/** The preset the draft embedding or reranker endpoint matches, or null for a custom (or disabled) one. */
export const matchEmbeddingPreset = (c: SystemCacheConfig): string | null => findPreset(EMBEDDING_PRESETS, c)
export const matchRerankPreset = (c: SystemCacheConfig): string | null => findPreset(RERANK_PRESETS, c)

export interface SecretDrafts { values: Record<CacheVaultSlot, string>; clear: Record<CacheVaultSlot, boolean> }
export const EMPTY_SECRET_DRAFTS: SecretDrafts = {
  values: { qdrant: "", embedding: "", rerank: "", classifier: "" },
  clear: { qdrant: false, embedding: false, rerank: false, classifier: false },
}
export type InfraErrorField =
  | "qdrant_collection" | "qdrant_url" | "embedding_base_url" | "rerank_base_url" | "classifier_base_url" | NumericFieldKey

export const pickEnum = <T extends string>(allowed: readonly T[], value: string): T | null => allowed.find((item) => item === value) ?? null
export const isValidQdrantCollection = (name: string): boolean => QDRANT_COLLECTION_RE.test(name.trim()) && !name.includes("..")
export const isValidEndpointUrl = (raw: string | null): boolean => !raw?.trim() || HTTP_URL_RE.test(raw.trim())
export const formatMs = (ms: number): string => (ms > 0 && ms < 1 ? "< 1 ms" : `${Math.round(ms).toLocaleString("en-US")} ms`)
export const resolveNumericTexts = (c: SystemCacheConfig | null, ov: Partial<Record<NumericFieldKey, string>>): Record<NumericFieldKey, string> => {
  const get = (k: NumericFieldKey) => ov[k] ?? (c ? String(Math.round(c[k] / NUMERIC_SPECS[k].scale)) : "")
  return { embedding_dimensions: get("embedding_dimensions"), lookup_timeout_ms: get("lookup_timeout_ms"), max_cache_bytes: get("max_cache_bytes"), max_entries: get("max_entries"), cleanup_interval_seconds: get("cleanup_interval_seconds") }
}
export function parseNumericField(key: NumericFieldKey, raw: string): number | null {
  const spec = NUMERIC_SPECS[key], num = raw.trim() ? Number(raw) : Number.NaN
  return Number.isInteger(num) && num >= spec.min && num <= spec.max ? num * spec.scale : null
}

function collectNumericErrors(config: SystemCacheConfig, texts: Partial<Record<NumericFieldKey, string>>, errors: Partial<Record<InfraErrorField, string>>) {
  for (const key of ["embedding_dimensions", ...ADVANCED_NUMERIC_KEYS] as const) {
    if (key === "embedding_dimensions" && config.embedding_backend === "none") continue
    const text = texts[key]
    if (text !== undefined && parseNumericField(key, text) === null) errors[key] = `Enter a whole number from ${NUMERIC_SPECS[key].min.toLocaleString()} to ${NUMERIC_SPECS[key].max.toLocaleString()}`
  }
}

export function validateDraftErrors(config: SystemCacheConfig, numericTexts: Partial<Record<NumericFieldKey, string>>): Partial<Record<InfraErrorField, string>> {
  const errors: Partial<Record<InfraErrorField, string>> = {}
  if (config.backend === "qdrant" && !isValidQdrantCollection(config.qdrant_collection)) {
    errors.qdrant_collection = "Use 1–128 letters, digits, dots, hyphens, or underscores without '..'"
  }
  const urlRules: Array<[boolean, InfraErrorField, string | null]> = [
    [config.backend === "qdrant", "qdrant_url", config.qdrant_url],
    [config.embedding_backend === "tei" || config.embedding_backend === "openai_compat", "embedding_base_url", config.embedding_base_url],
    [config.rerank_backend !== "none", "rerank_base_url", config.rerank_base_url],
    [config.classifier_backend === "systemone_http", "classifier_base_url", config.classifier_base_url],
  ]
  for (const [active, field, value] of urlRules) if (active && !isValidEndpointUrl(value)) errors[field] = URL_ERROR
  collectNumericErrors(config, numericTexts, errors)
  return errors
}

export function countConfigChanges(saved: SystemCacheConfig, draft: SystemCacheConfig, secrets: SecretDrafts): number {
  const effective = sanitizeInactiveFields(saved, draft)
  return (Object.keys(saved) as Array<keyof SystemCacheConfig>).filter((k) => effective[k] !== saved[k]).length +
    CACHE_VAULT_SLOTS.filter((slot) => secrets.clear[slot] || secrets.values[slot].trim().length > 0).length
}
export const willResetVectorNamespace = (saved: SystemCacheConfig, draft: SystemCacheConfig): boolean =>
  saved.embedding_backend !== "none" && draft.embedding_backend !== "none" &&
  (saved.embedding_backend !== draft.embedding_backend || (saved.embedding_model ?? "") !== (draft.embedding_model ?? "") || saved.embedding_dimensions !== draft.embedding_dimensions)

function sanitizeInactiveFields(saved: SystemCacheConfig, draft: SystemCacheConfig): SystemCacheConfig {
  const qdrant = draft.backend === "qdrant", col = draft.qdrant_collection.trim()
  return {
    ...draft, qdrant_url: qdrant ? draft.qdrant_url : saved.qdrant_url,
    qdrant_collection: qdrant || isValidQdrantCollection(col) ? col : saved.qdrant_collection.trim(),
    embedding_base_url: isEmbedHttp(draft) ? draft.embedding_base_url : saved.embedding_base_url,
    rerank_base_url: draft.rerank_backend !== "none" ? draft.rerank_base_url : saved.rerank_base_url,
    classifier_base_url: draft.classifier_backend === "systemone_http" ? draft.classifier_base_url : saved.classifier_base_url,
  }
}

export function buildSystemConfigUpdate(loaded: CacheSystemConfigResponse, draft: SystemCacheConfig, secrets: SecretDrafts): CacheSystemConfigUpdate {
  const keys: CacheApiKeyFields = {}
  for (const slot of CACHE_VAULT_SLOTS) if (!secrets.clear[slot] && secrets.values[slot].trim()) keys[`${slot}_api_key`] = secrets.values[slot].trim()
  return {
    expected_revision: loaded.revision, config: sanitizeInactiveFields(loaded.config, draft), ...keys,
    clear_qdrant_api_key: secrets.clear.qdrant, clear_embedding_api_key: secrets.clear.embedding,
    clear_rerank_api_key: secrets.clear.rerank, clear_classifier_api_key: secrets.clear.classifier,
  }
}

const DISPLAY_TOKENS: Record<string, string> = {
  "openrouter jev": "OpenRouter", systemone_http: "SystemOne HTTP", systemone_mock: "SystemOne Mock", openrouter_jev: "OpenRouter",
  openai_compat: "OpenAI-compatible", cohere_v2: "Cohere v2", exact_only: "Exact only", sensitive_or_pii: "sensitive or PII",
  semi_static: "Semi-static", short_lived: "Short-lived", realtime: "Real-time", evergreen: "Evergreen", qdrant: "Qdrant", sqlite: "SQLite",
}
const DISPLAY_TOKEN_RE = new RegExp(`\\b(${Object.keys(DISPLAY_TOKENS).join("|").replace(/ /g, "\\s+")})\\b`, "gi")
export function humanizeCacheText(raw: string): string {
  const text = raw.replace(/\s+/g, " ").trim().replace(/\.+$/, "").replace(DISPLAY_TOKEN_RE, (m) => DISPLAY_TOKENS[m.toLowerCase().replace(/\s+/g, " ")] ?? m)
  return text ? `${text[0]?.toUpperCase() ?? ""}${text.slice(1)}` : ""
}

const TARGET_CONFIG_FIELDS: Record<CacheTestTarget, readonly (keyof SystemCacheConfig)[]> = {
  vector_store: ["backend", "qdrant_url", "qdrant_collection"], rerank: ["rerank_backend", "rerank_base_url", "rerank_model"],
  embedding: ["embedding_backend", "embedding_base_url", "embedding_model", "embedding_dimensions"], classifier: ["classifier_backend", "classifier_base_url", "classifier_model"],
}
export const targetProbeError = (target: CacheTestTarget, errors: Partial<Record<keyof SystemCacheConfig, string>>): string | null =>
  TARGET_CONFIG_FIELDS[target].map((f) => errors[f]).find((e): e is string => Boolean(e)) ?? null
export const probeTargetsForPatch = (patch: Partial<SystemCacheConfig>): CacheTestTarget[] =>
  CACHE_TEST_TARGETS.filter((t) => TARGET_CONFIG_FIELDS[t].some((k) => k in patch))
const isEmbedHttp = (c: SystemCacheConfig): boolean => c.embedding_backend === "tei" || c.embedding_backend === "openai_compat"
const optKey = (s: SecretDrafts, slot: CacheVaultSlot): CacheApiKeyFields => (!s.clear[slot] && s.values[slot].trim() ? { [`${slot}_api_key`]: s.values[slot].trim() } : {})
const PROBE_BUILDERS: Record<CacheTestTarget, (c: SystemCacheConfig, s: SecretDrafts) => CacheConnectionTestRequest> = {
  vector_store: (c, s) => ({ target: "vector_store", backend: c.backend, qdrant_url: c.qdrant_url, qdrant_collection: c.qdrant_collection.trim() || null, ...optKey(s, "qdrant") }),
  embedding: (c, s) => ({ target: "embedding", embedding_backend: c.embedding_backend, embedding_base_url: isEmbedHttp(c) ? c.embedding_base_url : null, embedding_model: c.embedding_model, embedding_dimensions: c.embedding_dimensions, ...(isEmbedHttp(c) ? optKey(s, "embedding") : {}) }),
  rerank: (c, s) => ({ target: "rerank", rerank_backend: c.rerank_backend, rerank_base_url: c.rerank_base_url, rerank_model: c.rerank_model, ...optKey(s, "rerank") }),
  classifier: (c, s) => ({ target: "classifier", classifier_backend: c.classifier_backend, classifier_base_url: c.classifier_backend === "systemone_http" ? c.classifier_base_url : null, classifier_model: c.classifier_backend === "systemone_http" ? c.classifier_model : null, ...(c.classifier_backend === "systemone_http" ? optKey(s, "classifier") : {}) }),
}
export const buildProbeRequest = (target: CacheTestTarget, config: SystemCacheConfig, secrets: SecretDrafts): CacheConnectionTestRequest => PROBE_BUILDERS[target](config, secrets)
