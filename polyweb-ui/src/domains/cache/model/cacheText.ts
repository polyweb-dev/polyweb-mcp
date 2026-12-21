/** Display text shared by cache admin screens. */

const DISPLAY_TOKENS: Record<string, string> = {
  "openrouter jev": "OpenRouter", systemone_http: "SystemOne HTTP", systemone_mock: "SystemOne Mock", openrouter_jev: "OpenRouter", gemini: "Google Gemini",
  openai_compat: "OpenAI-compatible", cohere_v2: "Cohere v2", exact_only: "Exact only", sensitive_or_pii: "sensitive or PII",
  semi_static: "Semi-static", short_lived: "Short-lived", realtime: "Real-time", evergreen: "Evergreen", qdrant: "Qdrant", sqlite: "SQLite",
}
const DISPLAY_TOKEN_RE = new RegExp(`\\b(${Object.keys(DISPLAY_TOKENS).join("|").replace(/ /g, "\\s+")})\\b`, "gi")
export function humanizeCacheText(raw: string): string {
  const text = raw.replace(/\s+/g, " ").trim().replace(/\.+$/, "").replace(DISPLAY_TOKEN_RE, (m) => DISPLAY_TOKENS[m.toLowerCase().replace(/\s+/g, " ")] ?? m)
  return text ? `${text[0]?.toUpperCase() ?? ""}${text.slice(1)}` : ""
}
