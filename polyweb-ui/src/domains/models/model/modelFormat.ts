/** Display copy and formatters for capability bindings. */
import type { ActiveCapability, CapabilityBinding, ModelProtocol } from "./modelsTypes"
import { isBindingActive } from "./bindingDraft"

interface CapabilityCopy { label: string; title: string; description: string; offNote: string }
export const CAPABILITY_COPY: Record<ActiveCapability, CapabilityCopy> = {
  embedding: {
    label: "Embeddings", title: "Embedding model", description: "Dense query encoder for semantic and hybrid cache recall",
    offNote: "Embeddings are off. The cache matches queries by exact text and keywords only",
  },
  rerank: {
    label: "Reranking", title: "Reranker model", description: "Cross-encoder that verifies gray-zone semantic matches",
    offNote: "Reranking is off. Gray-zone matches rely on the similarity thresholds alone",
  },
  decisions: {
    label: "Decisions", title: "Decisions model (System One)", description: "Classifies query volatility into evergreen, semi-static, dynamic, or real-time lifetimes",
    offNote: "Built-in heuristic rules classify queries while a Decisions model is off",
  },
}

const PROTOCOL_LABELS: Record<ModelProtocol, string> = {
  none: "Disabled", openai_compat: "OpenAI-compatible", tei: "TEI", fastembed: "FastEmbed", cohere_v2: "Cohere v2",
  heuristic: "Heuristic", systemone_http: "SystemOne HTTP", systemone_mock: "SystemOne Mock",
}

/** "OpenRouter · baai/bge-m3", "Heuristic", or "Off". */
export function bindingSummary(binding: CapabilityBinding | null, presetLabel: string | null): string {
  if (binding === null || !binding.enabled || binding.backend === "none") return "Off"
  if (!isBindingActive(binding)) return PROTOCOL_LABELS[binding.backend]
  const provider = presetLabel ?? PROTOCOL_LABELS[binding.backend]
  return binding.model ? `${provider} · ${binding.model}` : provider
}
