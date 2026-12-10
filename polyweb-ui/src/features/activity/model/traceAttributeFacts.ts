import type { TraceEvent } from "@/domains/activity"
import { categoryLabel, formatCacheAge, formatCacheTierLabel } from "@/domains/cache"

interface TraceAttributeFact {
  label: string
  value: string
}

function count(value: unknown): string | null {
  return typeof value === "number" && Number.isFinite(value) && value >= 0
    ? value.toLocaleString("en-US") : null
}

function contentSize(value: unknown): string | null {
  if (typeof value !== "number" || !Number.isFinite(value) || value < 0) return null
  if (value < 1000) return `${value.toLocaleString("en-US")} bytes`
  const [amount, unit] = value < 1_000_000 ? [value / 1000, "KB"] : [value / 1_000_000, "MB"]
  return `${amount.toLocaleString("en-US", { maximumFractionDigits: 1 })} ${unit}`
}

function booleanText(value: unknown): string | null {
  return typeof value === "boolean" ? (value ? "Yes" : "No") : null
}

function cacheTierText(value: unknown): string | null {
  return typeof value === "string" && value !== "" ? formatCacheTierLabel(value) : null
}

function cacheAgeText(value: unknown): string | null {
  return typeof value === "number" && Number.isFinite(value) && value >= 0
    ? formatCacheAge(value)
    : null
}

function cacheCategoryText(value: unknown): string | null {
  return typeof value === "string" && value !== "" ? categoryLabel(value) : null
}

function similarityText(value: unknown): string | null {
  return typeof value === "number" && Number.isFinite(value)
    ? `${Math.round(value * 100)}%`
    : null
}

function millisText(value: unknown): string | null {
  return typeof value === "number" && Number.isFinite(value) && value >= 0
    ? `${value.toFixed(1)} ms`
    : null
}

const FACTS = [
  { key: "result_count", label: "Results", format: count },
  { key: "content_length", label: "Content length", format: contentSize },
  { key: "pdf_pages", label: "PDF pages", format: count },
  { key: "enhanced", label: "Enhanced", format: booleanText },
  { key: "polyweb.cache.tier", label: "Cache tier", format: cacheTierText },
  { key: "polyweb.cache.age_seconds", label: "Cache age", format: cacheAgeText },
  { key: "polyweb.cache.category", label: "Category", format: cacheCategoryText },
  { key: "polyweb.cache.similarity", label: "Similarity", format: similarityText },
  { key: "polyweb.cache.model_inference_ms", label: "Model inference", format: millisText },
  { key: "polyweb.cache.passthrough_ms", label: "Polyweb pass-through", format: millisText },
] as const

type FactKey = (typeof FACTS)[number]["key"]

/** Zero PDF pages, and "not enhanced" on a trace without PDF pages, are noise. */
function isQuietFact(key: FactKey, raw: unknown, pdfPages: unknown): boolean {
  if (key === "pdf_pages") return raw === 0
  if (key === "enhanced") return raw === false && !(typeof pdfPages === "number" && pdfPages > 0)
  return false
}

export function traceAttributeFacts(events: readonly TraceEvent[]): TraceAttributeFact[] {
  const pdfPages = events.findLast((event) => count(event.attributes.pdf_pages) !== null)?.attributes.pdf_pages
  return FACTS.flatMap(({ key, label, format }) => {
    const event = events.findLast((candidate) => format(candidate.attributes[key]) !== null)
    if (isQuietFact(key, event?.attributes[key], pdfPages)) return []
    const value = event === undefined ? null : format(event.attributes[key])
    return value === null ? [] : [{ label, value }]
  })
}
