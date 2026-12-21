/** Pure prerequisite status of the system cache retrieval policy: vector store, embedding, and reranker. */
import { formatBackendLabel, type SystemCacheConfig } from "@/domains/cache"
import type { TagTone } from "@/shared/ui/Tag"

export interface CachePrerequisite { id: "vector" | "embedding" | "rerank"; label: string; status: string; tone: TagTone; linksToModels: boolean }

const BACKEND_LABELS: Record<string, string> = {
  tei: "TEI", openai_compat: "OpenAI-compatible", fastembed: "FastEmbed", cohere_v2: "Cohere v2",
}

/** Dense and hybrid recall cannot run without an embedding model. */
export const needsEmbedding = (c: SystemCacheConfig): boolean =>
  (c.retrieval_mode === "dense" || c.retrieval_mode === "hybrid") && c.embedding_backend === "none"

function modelPrerequisite(id: "embedding" | "rerank", label: string, m: { off: boolean; name: string | null; backend: string }, missing: boolean): CachePrerequisite {
  return m.off ? { id, label, status: "Disabled", tone: missing ? "warning" : "neutral", linksToModels: true }
    : { id, label, status: `Configured (${m.name?.trim() || BACKEND_LABELS[m.backend] || m.backend})`, tone: "success", linksToModels: true }
}

export function cachePrerequisites(c: SystemCacheConfig): CachePrerequisite[] {
  return [
    { id: "vector", label: "Vector store", status: `${formatBackendLabel(c.backend)} ${c.backend === "sqlite" ? "ready" : "configured"}`, tone: "success", linksToModels: false },
    modelPrerequisite("embedding", "Embedding model", { off: c.embedding_backend === "none", name: c.embedding_model, backend: c.embedding_backend }, needsEmbedding(c)),
    modelPrerequisite("rerank", "Reranker", { off: c.rerank_backend === "none", name: c.rerank_model, backend: c.rerank_backend }, false),
  ]
}
