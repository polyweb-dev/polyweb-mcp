/** Provider option lists and optional endpoint presets for cache embedding, reranker, and classifier models. */
import type { SelectOption } from "@/shared/ui/select"
import type { ClassifierBackendKind, EmbeddingBackendKind, RerankBackendKind } from "./systemCacheTypes"

const toOptions = (rows: ReadonlyArray<readonly [string, string, string?]>): SelectOption[] =>
  rows.map(([value, label, description]) => (description ? { value, label, description } : { value, label }))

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
const MOCK_CLASSIFIER_OPTION: SelectOption = { value: "systemone_mock", label: "SystemOne Mock", description: "Legacy mock; falls back to heuristic" }
/** Classifier choices; the legacy mock appears only while it is the current value. */
export const classifierOptions = (current: ClassifierBackendKind | null): SelectOption[] =>
  current === "systemone_mock" ? [...BASE_CLASSIFIER_OPTIONS, MOCK_CLASSIFIER_OPTION] : BASE_CLASSIFIER_OPTIONS

const labelOf = (options: readonly SelectOption[], value: string): string => options.find((o) => o.value === value)?.label ?? value
export const rerankBackendLabel = (backend: RerankBackendKind): string => labelOf(RERANK_BACKEND_OPTIONS, backend)
export const classifierBackendLabel = (backend: ClassifierBackendKind): string => labelOf([...BASE_CLASSIFIER_OPTIONS, MOCK_CLASSIFIER_OPTION], backend)

/** An optional template: applying it pre-fills fields that stay freely editable afterwards. */
export interface CachePreset<TPatch> { id: string; label: string; description: string; patch: TPatch }

export interface ClassifierEndpoint { classifier_backend: ClassifierBackendKind | null; classifier_base_url: string | null; classifier_model: string | null }
export interface RerankEndpoint { rerank_backend: RerankBackendKind | null; rerank_base_url: string | null; rerank_model: string | null }
export interface EmbeddingEndpoint { embedding_backend: EmbeddingBackendKind; embedding_base_url: string | null; embedding_model: string | null; embedding_dimensions: number }
type ClassifierPatch = { classifier_backend: "systemone_http"; classifier_base_url: string; classifier_model: string }
type RerankPatch = { rerank_backend: RerankBackendKind; rerank_base_url: string; rerank_model: string }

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
/** The preset the classifier endpoint matches, or null for a custom endpoint. */
export const matchClassifierPreset = (c: ClassifierEndpoint): string | null =>
  c.classifier_backend !== "systemone_http" ? null
    : CLASSIFIER_PRESETS.find((p) => classifierKey(p.patch.classifier_base_url, p.patch.classifier_model) === classifierKey(c.classifier_base_url, c.classifier_model))?.id ?? null

type EmbeddingPatch = { embedding_backend: EmbeddingBackendKind; embedding_base_url: string | null; embedding_model: string; embedding_dimensions: number }
const ORAI_V1 = "https://openrouter.ai/api/v1", JINA_SMALL = "jinaai/jina-embeddings-v2-small-en"
const embedPreset = (id: string, label: string, description: string, p: [EmbeddingBackendKind, string | null, string, number]): CachePreset<EmbeddingPatch> =>
  ({ id, label, description, patch: { embedding_backend: p[0], embedding_base_url: p[1], embedding_model: p[2], embedding_dimensions: p[3] } })
export const EMBEDDING_PRESETS: readonly CachePreset<EmbeddingPatch>[] = [
  embedPreset("openrouter-bge-m3-512", "OpenRouter — BGE-M3 (512d MRL)", `${ORAI_V1} · baai/bge-m3 · 512d`, ["openai_compat", ORAI_V1, "baai/bge-m3", 512]),
  embedPreset("openrouter-bge-m3-1024", "OpenRouter — BGE-M3 (1024d)", `${ORAI_V1} · baai/bge-m3 · 1024d`, ["openai_compat", ORAI_V1, "baai/bge-m3", 1024]),
  embedPreset("openai-text-embedding-3-small", "OpenAI — text-embedding-3-small", "https://api.openai.com/v1 · text-embedding-3-small · 512d", ["openai_compat", "https://api.openai.com/v1", "text-embedding-3-small", 512]),
  embedPreset("local-tei-jina-small", "Local TEI — Jina v2 Small", "http://localhost:8081 · 512d · keyless", ["tei", "http://localhost:8081", JINA_SMALL, 512]),
  embedPreset("local-openai-embed", "Local OpenAI-compatible", "http://localhost:8081/v1 · 512d · keyless", ["openai_compat", "http://localhost:8081/v1", JINA_SMALL, 512]),
  embedPreset("local-fastembed", "Local FastEmbed (CPU)", "in-process · BAAI/bge-small-en-v1.5 · 384d", ["fastembed", null, "BAAI/bge-small-en-v1.5", 384]),
]
const rerankPreset = (id: string, label: string, description: string, p: [RerankBackendKind, string, string]): CachePreset<RerankPatch> =>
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
const findPreset = <T extends object>(presets: readonly CachePreset<T>[], c: object): string | null => {
  const values = new Map(Object.entries(c))
  return presets.find((p) => Object.entries(p.patch).every(([k, v]) => presetValueMatches(k, v, values.get(k))))?.id ?? null
}
/** The preset the embedding endpoint matches, or null for a custom (or disabled) one. */
export const matchEmbeddingPreset = (c: EmbeddingEndpoint): string | null => findPreset(EMBEDDING_PRESETS, c)
/** The preset the reranker endpoint matches, or null for a custom, disabled, or inherited one. */
export const matchRerankPreset = (c: RerankEndpoint): string | null => findPreset(RERANK_PRESETS, c)
