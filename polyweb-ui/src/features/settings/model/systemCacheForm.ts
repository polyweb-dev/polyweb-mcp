/**
 * Pure form helpers, validation bounds, option catalogs, and target-scoped probe
 * payload builders for the system-wide cache infrastructure panel.
 */
import type {
  CacheConnectionTestRequest,
  CacheSystemConfigResponse,
  CacheSystemConfigUpdate,
  CacheTestTarget,
  SystemCacheConfig,
} from "@/domains/cache"
import type { SelectOption } from "@/shared/ui/select"

export const BYTES_PER_MIB = 1024 * 1024

export const QDRANT_COLLECTION_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/

export const INFRA_BOUNDS = {
  embeddingDimensions: { min: 64, max: 4096, step: 1, integer: true },
  maxCacheMb: { min: 1, max: 102_400, step: 16, integer: true },
  maxEntries: { min: 100, max: 10_000_000, step: 1000, integer: true },
  lookupTimeoutMs: { min: 20, max: 5000, step: 25, integer: true },
  cleanupIntervalSeconds: { min: 10, max: 86_400, step: 30, integer: true },
} as const

export function isValidQdrantCollection(name: string): boolean {
  return QDRANT_COLLECTION_RE.test(name.trim())
}

export const BACKEND_OPTIONS: SelectOption[] = [
  {
    value: "sqlite",
    label: "Embedded SQLite",
    description: "Zero-dependency local float32 vector + FTS5 BM25 store",
  },
  {
    value: "qdrant",
    label: "Qdrant (Docker / Enterprise)",
    description: "Swappable external vector DB over HTTP REST",
  },
]

export const RETRIEVAL_MODE_OPTIONS: SelectOption[] = [
  { value: "exact_only", label: "Exact only", description: "Fast L1 hash + L3 URL matching only" },
  { value: "bm25", label: "BM25 lexical", description: "Keyword + entity-aware FTS5 matching" },
  { value: "dense", label: "Dense semantic", description: "Embedding cosine similarity + rerank" },
  { value: "hybrid", label: "Hybrid RRF", description: "Dense + BM25 fused via Reciprocal Rank Fusion" },
]

export const EMBEDDING_BACKEND_OPTIONS: SelectOption[] = [
  { value: "none", label: "Disabled" },
  { value: "tei", label: "Hugging Face TEI", description: "Self-hosted /embed HTTP service" },
  { value: "openai_compat", label: "OpenAI-compatible", description: "/v1/embeddings endpoint" },
  { value: "fastembed", label: "FastEmbed (in-process CPU)", description: "Optional local ONNX runtime" },
]

export const RERANK_BACKEND_OPTIONS: SelectOption[] = [
  { value: "none", label: "Disabled" },
  { value: "tei", label: "Hugging Face TEI", description: "Cross-encoder /rerank endpoint" },
  { value: "cohere_v2", label: "Cohere v2", description: "Cross-encoder /v2/rerank endpoint" },
]

export const CLASSIFIER_BACKEND_OPTIONS: SelectOption[] = [
  { value: "heuristic", label: "Fast heuristic", description: "Sub-millisecond regex & temporal rules" },
  {
    value: "systemone_mock",
    label: "SystemOne Mock (CPU)",
    description: "Structured volatility taxonomy mock for CPU hosts",
  },
  {
    value: "systemone_http",
    label: "SystemOne HTTP endpoint",
    description: "External SystemOne classification model API",
  },
]

export interface SecretDrafts {
  qdrant: string
  embedding: string
  rerank: string
  classifier: string
  clearQdrant: boolean
  clearEmbedding: boolean
  clearRerank: boolean
  clearClassifier: boolean
}

export const EMPTY_SECRET_DRAFTS: SecretDrafts = {
  qdrant: "",
  embedding: "",
  rerank: "",
  classifier: "",
  clearQdrant: false,
  clearEmbedding: false,
  clearRerank: false,
  clearClassifier: false,
}

/**
 * True when edited embedding settings diverge from the persisted config in a way
 * that isolates a new vector namespace/collection on save.
 */
export function willResetVectorNamespace(
  saved: SystemCacheConfig,
  draft: SystemCacheConfig
): boolean {
  if (saved.embeddingBackend === "none" && draft.embeddingBackend === "none") return false
  return (
    saved.embeddingBackend !== draft.embeddingBackend ||
    (saved.embeddingModel ?? "") !== (draft.embeddingModel ?? "") ||
    saved.embeddingDimensions !== draft.embeddingDimensions
  )
}

type ProbeBuilder = (config: SystemCacheConfig, secrets: SecretDrafts) => CacheConnectionTestRequest

function optionalKey<K extends string>(key: K, value: string): Partial<Record<K, string>> {
  return value ? ({ [key]: value } as Partial<Record<K, string>>) : {}
}

const PROBE_BUILDERS: Record<CacheTestTarget, ProbeBuilder> = {
  vector_store: (config, secrets) =>
    config.backend === "qdrant"
      ? {
          target: "vector_store",
          backend: "qdrant",
          qdrantUrl: config.qdrantUrl,
          qdrantCollection: config.qdrantCollection.trim(),
          ...optionalKey("qdrantApiKey", secrets.qdrant),
        }
      : {
          target: "vector_store",
          backend: "sqlite",
        },
  embedding: (config, secrets) => ({
    target: "embedding",
    embeddingBackend: config.embeddingBackend,
    embeddingBaseUrl: config.embeddingBaseUrl,
    embeddingModel: config.embeddingModel,
    embeddingDimensions: config.embeddingDimensions,
    ...optionalKey("embeddingApiKey", secrets.embedding),
  }),
  rerank: (config, secrets) => ({
    target: "rerank",
    rerankBackend: config.rerankBackend,
    rerankBaseUrl: config.rerankBaseUrl,
    rerankModel: config.rerankModel,
    ...optionalKey("rerankApiKey", secrets.rerank),
  }),
  classifier: (config, secrets) => ({
    target: "classifier",
    classifierBackend: config.classifierBackend,
    classifierBaseUrl: config.classifierBaseUrl,
    classifierModel: config.classifierModel,
    ...optionalKey("classifierApiKey", secrets.classifier),
  }),
}

/**
 * Build a connection-test request containing ONLY the fields and draft secret
 * belonging to the probed target (never leaking sibling subsystems' draft keys).
 */
export function buildConnectionTestRequest(
  target: CacheTestTarget,
  config: SystemCacheConfig,
  secrets: SecretDrafts
): CacheConnectionTestRequest {
  return PROBE_BUILDERS[target](config, secrets)
}

export function buildSystemConfigUpdate(
  current: CacheSystemConfigResponse,
  draft: SystemCacheConfig,
  secrets: SecretDrafts
): CacheSystemConfigUpdate {
  const trimmedCollection = draft.qdrantCollection.trim()
  const qdrantCollection =
    draft.backend === "sqlite" && !isValidQdrantCollection(trimmedCollection)
      ? current.config.qdrantCollection.trim()
      : trimmedCollection
  return {
    expectedRevision: current.revision,
    config: { ...draft, qdrantCollection },
    ...(secrets.qdrant ? { qdrantApiKey: secrets.qdrant } : {}),
    clearQdrantApiKey: secrets.clearQdrant,
    ...(secrets.embedding ? { embeddingApiKey: secrets.embedding } : {}),
    clearEmbeddingApiKey: secrets.clearEmbedding,
    ...(secrets.rerank ? { rerankApiKey: secrets.rerank } : {}),
    clearRerankApiKey: secrets.clearRerank,
    ...(secrets.classifier ? { classifierApiKey: secrets.classifier } : {}),
    clearClassifierApiKey: secrets.clearClassifier,
  }
}
