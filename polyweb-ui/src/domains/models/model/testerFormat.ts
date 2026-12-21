/** Pure readout formatting for capability connection tests. */
import { redactSecrets } from "@/shared/lib/redactSecrets"
import type { ModelConnectionTestResponse } from "./modelsTypes"

const CATEGORY_LABELS: Record<string, string> = {
  evergreen: "Evergreen", semi_static: "Semi-static", dynamic: "Dynamic", realtime: "Real-time",
}

function scrubValue(value: unknown, keys: readonly string[], depth = 0): unknown {
  if (typeof value === "string") return redactSecrets(value, keys)
  if (depth >= 4 || value === null || typeof value !== "object") return value
  if (Array.isArray(value)) return value.map((item) => scrubValue(item, keys, depth + 1))
  const out: Record<string, unknown> = {}
  for (const [k, v] of Object.entries(value as Record<string, unknown>)) {
    out[redactSecrets(k, keys)] = scrubValue(v, keys, depth + 1)
  }
  return out
}

/** The probe readout with the typed key scrubbed from error, details, and decision payloads. */
export function scrubTestResult(result: ModelConnectionTestResponse, keys: readonly string[]): ModelConnectionTestResponse {
  const scrub = (text: string | null) => (text === null ? null : redactSecrets(text, keys))
  const decision = result.decision === null ? null : (scrubValue(result.decision, keys) as Record<string, unknown>)
  return { ...result, error: scrub(result.error), details: scrub(result.details), decision }
}

const humanizeKey = (key: string): string => {
  const text = key.replace(/_/g, " ")
  return `${text[0]?.toUpperCase() ?? ""}${text.slice(1)}`
}

function formatValue(key: string, value: unknown): string | null {
  if (typeof value === "string") {
    const trimmed = value.trim()
    if (!trimmed) return null
    if (key === "model") return trimmed
    return CATEGORY_LABELS[trimmed] ?? trimmed.replace(/_/g, " ")
  }
  if (typeof value === "number") return Number.isInteger(value) ? String(value) : value.toFixed(3)
  if (typeof value === "boolean") return value ? "Yes" : "No"
  return null
}

function flattenDecision(decision: Record<string, unknown>): Array<[string, unknown]> {
  const entries: Array<[string, unknown]> = []
  for (const [key, value] of Object.entries(decision)) {
    if (value !== null && typeof value === "object" && !Array.isArray(value)) {
      for (const [subKey, subVal] of Object.entries(value as Record<string, unknown>)) {
        entries.push([subKey === "choice" || subKey === "confidence" ? subKey : `${key}_${subKey}`, subVal])
      }
    } else {
      entries.push([key, value])
    }
  }
  return entries
}

/** The decision's scalar and nested selection/score facts as label/value rows. */
export function decisionRows(decision: Record<string, unknown> | null): Array<[string, string]> {
  if (decision === null) return []
  return flattenDecision(decision).flatMap(([key, value]): Array<[string, string]> => {
    const text = formatValue(key, value)
    return text === null ? [] : [[humanizeKey(key), text]]
  })
}

/** Lines of a multi-line sample input, trimmed, without blanks. */
export const sampleLines = (raw: string): string[] => raw.split("\n").map((line) => line.trim()).filter(Boolean)

/** "Detected 768d, configured 512d", "512-dimensional vectors", or null. */
export function dimensionText(result: ModelConnectionTestResponse): string | null {
  if (result.dimension_mismatch && result.dimensions !== null && result.configured_dimensions !== null) {
    return `Detected ${result.dimensions}d, configured ${result.configured_dimensions}d`
  }
  return result.dimensions !== null ? `${result.dimensions}-dimensional vectors` : null
}
