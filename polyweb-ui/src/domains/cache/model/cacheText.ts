/** Display text, endpoint URL checks, and client-side secret scrubbing shared by cache admin screens. */

const HTTP_URL_RE = /^https?:\/\/[^/\s?#\\@]+(?::\d+)?(?:\/[^\s?#\\]*)?$/i
export const ENDPOINT_URL_ERROR = "Enter a valid http or https URL without query or spaces"

/** An empty value is valid (the server default applies); anything else must be a plain http(s) URL. */
export const isValidEndpointUrl = (raw: string | null): boolean => !raw?.trim() || HTTP_URL_RE.test(raw.trim())
export const formatMs = (ms: number): string => (ms > 0 && ms < 1 ? "< 1 ms" : `${Math.round(ms).toLocaleString("en-US")} ms`)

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

const REDACTED = "[redacted]"
const REGEX_META_RE = /[.*+?^${}()|[\]\\]/g
const PCT_HEX_RE = /%[0-9a-f]{2}/gi

const hexAtom = (c: string): string => (/[a-f]/i.test(c) ? `[${c.toUpperCase()}${c.toLowerCase()}]` : c)
const formToPattern = (form: string): string =>
  form
    .replace(REGEX_META_RE, "\\$&")
    .replace(PCT_HEX_RE, (hex) => `%${hexAtom(hex[1] ?? "")}${hexAtom(hex[2] ?? "")}`)

/** Replace every literal and URL-encoded occurrence (case-insensitive %XX, longest-first) of each non-empty secret. */
export function redactSecrets(text: string, secrets: readonly string[]): string {
  const forms = new Set<string>()
  for (const raw of secrets) {
    const secret = raw.trim()
    if (!secret) continue
    const encoded = encodeURIComponent(secret)
    forms.add(secret)
    forms.add(encoded)
    forms.add(encoded.replace(/%2F/gi, "/"))
  }
  if (forms.size === 0) return text
  const ordered = [...forms].sort((a, b) => b.length - a.length)
  return text.replace(new RegExp(ordered.map(formToPattern).join("|"), "g"), REDACTED)
}
