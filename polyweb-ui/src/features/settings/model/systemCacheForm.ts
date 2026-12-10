/**
 * Pure form helpers, option catalogs, and embedding-fingerprint change detection
 * for the system-wide cache infrastructure panel.
 */
import type {
  CacheConnectionTestRequest,
  CacheSystemConfigResponse,
  CacheSystemConfigUpdate,
  CacheTestTarget,
  SystemCacheConfig,
} from "@/domains/cache"
import type { SelectOption } from "@/shared/ui/select"

export const BACKEND_OPTIONS: SelectOption[] = [
  {
    value: "sqlite",
    label: "Embedded SQLite",
    description: "Zero-dependency local int8 vector + FTS5 BM25 store",
  },
  {
    value: "qdrant",
    label: "Qdrant (Docker / Enterprise)",
    description: "Swappable external vector DB supporting dense + sparse hybrid",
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
  { value: "http", label: "HTTP endpoint", description: "TEI, Cohere v2, or OpenAI-compat judge" },
  { value: "local", label: "Local cross-encoder", description: "Optional in-process model" },
]

export const RERANK_PROTOCOL_OPTIONS: SelectOption[] = [
  { value: "tei", label: "Hugging Face TEI (/rerank)" },
  { value: "cohere_v2", label: "Cohere v2 (/v2/rerank)" },
  { value: "openai_compat", label: "OpenAI micro-LLM judge" },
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

export function buildConnectionTestRequest(
  target: CacheTestTarget,
  config: SystemCacheConfig,
  secrets: SecretDrafts
): CacheConnectionTestRequest {
  return {
    target,
    backend: config.backend,
    qdrantUrl: config.qdrantUrl,
    qdrantCollection: config.qdrantCollection,
    ...(secrets.qdrant ? { qdrantApiKey: secrets.qdrant } : {}),
    embeddingBackend: config.embeddingBackend,
    embeddingBaseUrl: config.embeddingBaseUrl,
    embeddingModel: config.embeddingModel,
    embeddingDimensions: config.embeddingDimensions,
    ...(secrets.embedding ? { embeddingApiKey: secrets.embedding } : {}),
    rerankBackend: config.rerankBackend,
    rerankProtocol: config.rerankProtocol,
    rerankBaseUrl: config.rerankBaseUrl,
    rerankModel: config.rerankModel,
    ...(secrets.rerank ? { rerankApiKey: secrets.rerank } : {}),
    classifierBackend: config.classifierBackend,
    classifierBaseUrl: config.classifierBaseUrl,
    classifierModel: config.classifierModel,
    ...(secrets.classifier ? { classifierApiKey: secrets.classifier } : {}),
  }
}

export function buildSystemConfigUpdate(
  current: CacheSystemConfigResponse,
  draft: SystemCacheConfig,
  secrets: SecretDrafts
): CacheSystemConfigUpdate {
  return {
    expectedRevision: current.revision,
    config: draft,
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
