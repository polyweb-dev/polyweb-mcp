import type { TraceOperation, TraceOutcome } from "@/domains/activity"
import { toBackendId } from "@/domains/providers"

/** Activity list filters; `null` means every value. They live in the URL query. */
export interface ActivityFilters {
  operation: TraceOperation | null
  outcome: TraceOutcome | null
  provider: string | null
}

const OPERATIONS: readonly TraceOperation[] = ["search", "fetch"]
const OUTCOMES: readonly TraceOutcome[] = ["success", "partial", "error"]
const PROVIDER_SLUG = /^[a-z0-9][a-z0-9_-]{0,31}$/

function parseProvider(raw: string | null): string | null {
  if (raw === null) return null
  const normalized = raw.trim().toLowerCase()
  if (normalized === "" || normalized === "all" || !PROVIDER_SLUG.test(normalized)) return null
  return toBackendId(normalized)
}

/** Read the filters of `?operation=&outcome=&provider=`; an unknown value means every value. */
export function filtersFromSearch(params: URLSearchParams): ActivityFilters {
  const operation = params.get("operation")
  const outcome = params.get("outcome")
  return {
    operation: OPERATIONS.find((value) => value === operation) ?? null,
    outcome: OUTCOMES.find((value) => value === outcome) ?? null,
    provider: parseProvider(params.get("provider")),
  }
}

/** Write the filters into a copy of the query; an every-value filter is omitted. */
export function filtersToSearch(params: URLSearchParams, filters: ActivityFilters): URLSearchParams {
  const next = new URLSearchParams(params)
  for (const [key, value] of [
    ["operation", filters.operation],
    ["outcome", filters.outcome],
    ["provider", filters.provider],
  ] as const) {
    if (value == null) next.delete(key)
    else next.set(key, value)
  }
  return next
}
