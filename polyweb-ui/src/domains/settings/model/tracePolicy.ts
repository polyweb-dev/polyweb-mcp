/**
 * The system constraints on trace options.
 *
 * System detail is the ceiling and retention is capped by the system limit.
 */
import type { SettingsField } from "./settings"

export const METADATA_ONLY_REASON = "The system limit is metadata only."

const CACHE_SCOPE_RANK: Readonly<Record<string, number>> = {
  project: 0,
  project_private_write: 1,
  account: 2,
}

const CACHE_SCOPE_LIMIT_LABELS: Readonly<Record<string, string>> = {
  project: "project only",
  project_private_write: "shared read, private write",
}

function systemCeiling(field: SettingsField): unknown {
  return field.systemLimit ?? field.systemDefault
}

function cacheScopeReason(ceiling: unknown, option: string): string | null {
  if (typeof ceiling !== "string") return null
  const ceilingRank = CACHE_SCOPE_RANK[ceiling]
  const optionRank = CACHE_SCOPE_RANK[option]
  if (ceilingRank === undefined || optionRank === undefined || optionRank <= ceilingRank) return null
  const label = CACHE_SCOPE_LIMIT_LABELS[ceiling]
  return label === undefined ? "Restricted by system scope limit" : `System limit is ${label}`
}

/** Reason one enum option is disabled by the system, else `null`. */
export function disabledOptionReason(field: SettingsField, option: string): string | null {
  const ceiling = systemCeiling(field)
  if (field.id === "trace.detail" && ceiling === "metadata" && option === "full") {
    return METADATA_ONLY_REASON
  }
  if (field.id === "execution.cache_scope") {
    return cacheScopeReason(ceiling, option)
  }
  return null
}

/** Upper bound of a numeric field: the system limit when it is lower. */
export function numericMax(field: SettingsField, catalogMax: number): number {
  return typeof field.systemLimit === "number" ? Math.min(field.systemLimit, catalogMax) : catalogMax
}
