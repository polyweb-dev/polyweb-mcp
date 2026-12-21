/** Display copy and formatters for capability bindings. */
import type { ActiveCapability, DeploymentMode, ModelProtocol } from "./modelsTypes"

interface ModeCopy { label: string; description: string; examples: string }
/** How each deployment mode reads to an operator; the providers themselves come from the backend. */
export const DEPLOYMENT_MODE_COPY: Record<DeploymentMode, ModeCopy> = {
  cloud: { label: "Bring your own key", description: "Use your own API key with a hosted provider", examples: "Hosted APIs such as OpenRouter, Gemini, OpenAI, Cohere" },
  local: { label: "Local", description: "Models running on this machine. Fully private", examples: "FastEmbed, Ollama, LM Studio" },
  self_hosted: { label: "Self-hosted", description: "Your own server on a private network or VPC", examples: "TEI, vLLM, SystemOne gateways" },
  custom: { label: "Custom endpoint", description: "Any OpenAI-compatible or Decisions-compatible URL", examples: "Enterprise gateways and proxies" },
}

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
export const protocolLabel = (protocol: ModelProtocol): string => PROTOCOL_LABELS[protocol]
