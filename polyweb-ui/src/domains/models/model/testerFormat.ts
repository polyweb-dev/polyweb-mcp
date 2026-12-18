/** Pure readout formatting for capability connection tests. */
import { redactSecrets } from "@/shared/lib/redactSecrets"
import type { ModelConnectionTestResponse } from "./modelsTypes"

/** The probe readout with the typed key scrubbed from the server's error and details. */
export function scrubTestResult(result: ModelConnectionTestResponse, keys: readonly string[]): ModelConnectionTestResponse {
  const scrub = (text: string | null) => (text === null ? null : redactSecrets(text, keys))
  return { ...result, error: scrub(result.error), details: scrub(result.details) }
}

const humanizeKey = (key: string): string => {
  const text = key.replace(/_/g, " ")
  return `${text[0]?.toUpperCase() ?? ""}${text.slice(1)}`
}
function formatValue(value: unknown): string | null {
  if (typeof value === "string") return value.trim() ? value.replace(/_/g, " ") : null
  if (typeof value === "number") return Number.isInteger(value) ? String(value) : value.toFixed(3)
  if (typeof value === "boolean") return value ? "Yes" : "No"
  return null
}
/** The decision's scalar facts (category, confidence, …) as label/value rows; nested objects are left out. */
export function decisionRows(decision: Record<string, unknown> | null): Array<[string, string]> {
  if (decision === null) return []
  return Object.entries(decision).flatMap(([key, value]): Array<[string, string]> => {
    const text = formatValue(value)
    return text === null ? [] : [[humanizeKey(key), text]]
  })
}

/** Lines of a multi-line sample input, trimmed, without blanks. */
export const sampleLines = (raw: string): string[] => raw.split("\n").map((line) => line.trim()).filter(Boolean)

/** "Detected 768d, configured 512d", "512d", or null. */
export function dimensionText(result: ModelConnectionTestResponse): string | null {
  if (result.dimension_mismatch && result.dimensions !== null && result.configured_dimensions !== null) {
    return `Detected ${result.dimensions}d, configured ${result.configured_dimensions}d`
  }
  return result.dimensions !== null ? `${result.dimensions}-dimensional vectors` : null
}
