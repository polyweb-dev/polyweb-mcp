/** Pure prerequisite status of the system cache retrieval policy: vector store, embedding, and reranker. */
import { formatBackendLabel, rerankBackendLabel, type SystemCacheConfig } from "@/domains/cache"
import type { TagTone } from "@/shared/ui/Tag"
import { EMBEDDING_BACKEND_OPTIONS } from "./systemCacheForm"

export interface CachePrerequisite {
  id: "vector" | "embedding" | "rerank"
  label: string
  status: string
  tone: TagTone
  /** Model capabilities are configured on the Models page. */
  linksToModels: boolean
}

/** Dense and hybrid recall cannot run without an embedding model. */
export const needsEmbedding = (config: SystemCacheConfig): boolean =>
  (config.retrieval_mode === "dense" || config.retrieval_mode === "hybrid") && config.embedding_backend === "none"

const embeddingLabel = (config: SystemCacheConfig): string =>
  EMBEDDING_BACKEND_OPTIONS.find((option) => option.value === config.embedding_backend)?.label ?? config.embedding_backend

function modelPrerequisite(id: "embedding" | "rerank", label: string, model: { off: boolean; name: string | null; backend: string }, missing: boolean): CachePrerequisite {
  if (model.off) return { id, label, status: "Disabled", tone: missing ? "warning" : "neutral", linksToModels: true }
  return { id, label, status: `Configured (${model.name?.trim() || model.backend})`, tone: "success", linksToModels: true }
}

// Embedded SQLite is always ready; a remote store is only configured here, its reachability is probed on the Vector storage tab.
const vectorStatus = (config: SystemCacheConfig): string =>
  `${formatBackendLabel(config.backend)} ${config.backend === "sqlite" ? "ready" : "configured"}`

export function cachePrerequisites(config: SystemCacheConfig): CachePrerequisite[] {
  return [
    { id: "vector", label: "Vector store", status: vectorStatus(config), tone: "success", linksToModels: false },
    modelPrerequisite("embedding", "Embedding model", { off: config.embedding_backend === "none", name: config.embedding_model, backend: embeddingLabel(config) }, needsEmbedding(config)),
    modelPrerequisite("rerank", "Reranker", { off: config.rerank_backend === "none", name: config.rerank_model, backend: rerankBackendLabel(config.rerank_backend) }, false),
  ]
}
