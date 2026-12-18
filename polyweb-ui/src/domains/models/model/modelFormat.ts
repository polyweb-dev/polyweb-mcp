/** Display copy and formatters for capability bindings. */
import type { ActiveCapability, DeploymentMode, DiscoveredModel, ModelProtocol } from "./modelsTypes"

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

function compactCount(n: number): string {
  if (n >= 1_000_000) return `${Number((n / 1_000_000).toFixed(1))}M`
  if (n >= 1000) return `${Math.round(n / 1000)}K`
  return String(n)
}

function formatPricing(pricing: Record<string, string> | null): string | null {
  if (!pricing) return null
  let sawZero = false
  for (const [kind, value] of Object.entries(pricing)) {
    const trimmed = value.trim()
    if (!trimmed) continue
    const num = Number(trimmed)
    if (!Number.isFinite(num)) continue
    if (num > 0) return `$${Number((num * 1_000_000).toPrecision(3))} / 1M ${kind.replace(/_/g, " ")}`
    if (num === 0) sawZero = true
  }
  return sawZero ? "Free" : null
}

export function modelFacts(model: DiscoveredModel): string[] {
  const facts: string[] = []
  if (model.context_length !== null) facts.push(`${compactCount(model.context_length)} context`)
  if (model.dimensions !== null) facts.push(`${model.dimensions}d`)
  const price = formatPricing(model.pricing)
  if (price !== null) facts.push(price)
  return facts
}

export function filterModels(models: readonly DiscoveredModel[], query: string): DiscoveredModel[] {
  const words = query.toLowerCase().split(/\s+/).filter(Boolean)
  if (words.length === 0) return [...models]
  return models.filter((m) => {
    const haystack = `${m.id} ${m.name} ${m.description ?? ""}`.toLowerCase()
    return words.every((word) => haystack.includes(word))
  })
}

export function discoveryErrorText(error: string | null, statusCode: number | null): string {
  if (statusCode === 401 || statusCode === 403) return `Endpoint rejected the request (${statusCode}). Add an API key or adjust the server's auth settings`
  if (statusCode === 404) return "This endpoint does not list models (404). Enter a model ID by hand"
  const text = error?.trim().replace(/\.+$/, "")
  return text ? `${text[0]?.toUpperCase() ?? ""}${text.slice(1)}` : "Could not load models from this endpoint"
}
