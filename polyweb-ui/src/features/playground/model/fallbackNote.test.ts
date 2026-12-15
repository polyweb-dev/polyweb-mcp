import { describe, expect, it } from "vitest"
import type { ProviderWaterfallItem } from "@/domains/execution"
import { fallbackNote } from "./fallbackNote"

const item = (providerId: string, status: ProviderWaterfallItem["status"]): ProviderWaterfallItem => ({
  providerId, providerName: providerId.toUpperCase(), latencyMs: 10, status, resultsCount: 0, costCredits: 0,
})

describe("fallbackNote", () => {
  it("is null when the first provider answered", () => {
    expect(fallbackNote({ selectedProviderId: "exa", waterfall: [item("exa", "success")] })).toBeNull()
  })

  it("names the providers passed over before the answer", () => {
    expect(fallbackNote({
      selectedProviderId: "brave",
      waterfall: [item("exa", "rate_limited"), item("tavily", "failed"), item("brave", "success"), item("x", "skipped")],
    })).toBe("EXA (rate limited), TAVILY")
  })

  it("is null for a fused answer", () => {
    expect(fallbackNote({ selectedProviderId: "aggregated", waterfall: [item("exa", "failed")] })).toBeNull()
  })

  it("deduplicates repeated failed attempts for the same provider before fallback", () => {
    expect(fallbackNote({
      selectedProviderId: "brave",
      waterfall: [item("exa", "rate_limited"), item("exa", "rate_limited"), item("brave", "success")],
    })).toBe("EXA (rate limited)")
  })

  it("does not call a single fanout survivor a fallback", () => {
    expect(fallbackNote({
      selectedProviderId: "brave",
      participatingProviders: ["brave"],
      waterfall: [item("exa", "failed"), item("brave", "success")],
    })).toBeNull()
  })
})
