import type { RateBarView, RateProgressView } from "@/domains/dashboard"
import { callsText, formatQuotaCount, rateBarModel } from "./usdDisplay"
import { formatDateTime } from "@/shared/lib/formatTime"
import { groupDigits } from "./numberText"
import type { ProviderInfoFact } from "./providerInfoTypes"

/** One shown rate row: the bar view and its known count text. */
export interface RateBarRow {
  bar: RateBarView
  text: string
}

/** Search rows render before fetch rows; anything else keeps payload order. */
function compareOperation(a: RateProgressView, b: RateProgressView): number {
  if (a.operation === b.operation) return 0
  if (a.operation === "search") return -1
  if (b.operation === "search") return 1
  return 0
}

/**
 * Known parts of one rate amount; an incomplete entry yields no row.
 *
 * With whole requests, the request-unit counts floor through `callsText`, so a
 * decimal capacity never shows as a whole extra request. URL units and the
 * default path keep integer counts through `formatQuotaCount`.
 */
function rateText(bar: RateBarView, wholeRequests: boolean): string {
  const count = wholeRequests && bar.unit === "requests" ? callsText : formatQuotaCount
  const remaining = bar.remaining === null ? null : count(bar.remaining)
  const limit = bar.limit === null ? null : count(bar.limit)
  if (remaining === null || limit === null || Number(bar.limit) <= 0) return "Limit not reported"
  return groupDigits(remaining) + " of " + groupDigits(limit)
}

/**
 * The hour and day rate rows of one card.
 *
 * Only `1h` and `1d` entries become rows, an entry of an unsupported operation
 * never does, and an entry without a known amount yields no row. With the
 * shared flag, one row stands for each bucket and window.
 */
export function rateBarRows(
  progress: RateProgressView[],
  fetchAvailable: boolean,
  sharedBar: boolean,
): RateBarRow[] {
  const seenBuckets = new Set<string>()
  return [...progress]
    .sort(compareOperation)
    .filter((entry) => entry.window === "1h" || entry.window === "1d")
    .filter((entry) => entry.operation === "search" || fetchAvailable)
    .filter((entry) => {
      if (!sharedBar) return true
      const key = entry.bucket_id + "-" + entry.window
      if (seenBuckets.has(key)) return false
      seenBuckets.add(key)
      return true
    })
    .map((entry) => rateBarModel({ progress: entry }))
    .map((bar) => ({ bar, text: rateText(bar, sharedBar) }))
}

const WINDOW_WORDS = { "1h": ["hour", "this hour"], "1d": ["day", "today"] } as const

/** The popover facts of the rate windows the table shows as percents: "1,000 of 1,000 requests left this hour". */
export function rateWindowFacts(rows: RateBarRow[], sharedTitle: string | null): ProviderInfoFact[] {
  return rows.map(({ bar, text }) => {
    const [noun, period] = WINDOW_WORDS[bar.window as "1h" | "1d"]
    const value = bar.percentRemaining === null ? "Limit not reported" : `${text} ${bar.unit === "urls" ? "URLs" : "requests"} left ${period}`
    return { label: `${sharedTitle ?? (bar.operation === "search" ? "Search" : "Fetch")} · ${noun}`, value, note: bar.resetAt === null ? null : "Resets " + formatDateTime(bar.resetAt) }
  })
}
