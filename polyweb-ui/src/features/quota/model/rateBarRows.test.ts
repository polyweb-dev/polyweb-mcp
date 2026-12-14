import { describe, expect, it } from "vitest"
import type { RateProgressView } from "@/domains/dashboard"
import { rateBarRows, rateWindowFacts } from "./rateBarRows"

function entry(operation: "search" | "fetch", window: "1h" | "1d", unit: "requests" | "urls", remaining: string | null, limit: string | null): RateProgressView {
  return { bucket_id: `b:${operation}:${window}`, operation, window, unit, remaining, limit, reset_at: null, source: "vendor", confidence: "observed", kind: "rate", stale: false, enforceable: true }
}

describe("rateWindowFacts", () => {
  it("keeps the exact counts of the retired rate bars as popover facts", () => {
    const rows = rateBarRows([
      entry("fetch", "1d", "urls", "1000", "1000"),
      entry("search", "1h", "requests", "950", "1000"),
      entry("search", "1d", "requests", null, null),
    ], true, false)
    expect(rateWindowFacts(rows, null)).toEqual([
      { label: "Search · hour", value: "950 of 1,000 requests left this hour", note: null },
      { label: "Search · day", value: "Limit not reported", note: null },
      { label: "Fetch · day", value: "1,000 of 1,000 URLs left today", note: null },
    ])
  })

  it("uses the shared title for a provider whose search and fetch share one window", () => {
    const facts = rateWindowFacts(rateBarRows([entry("search", "1h", "requests", "10", "100")], true, true), "Search and fetch")
    expect(facts[0]?.label).toBe("Search and fetch · hour")
  })
})
