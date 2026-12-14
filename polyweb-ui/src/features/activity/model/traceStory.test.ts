import { describe, expect, it, vi } from "vitest"
import type { TraceDetail, TraceProviderAttempt } from "@/domains/activity"
import { traceStory } from "./traceStory"

const attempts = vi.hoisted(() => ({ list: [] as unknown[] }))
vi.mock("@/domains/activity", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/domains/activity")>(),
  deriveProviderAttempts: () => attempts.list,
}))

const attempt = (providerLabel: string, outcome: TraceProviderAttempt["outcome"], error: string | null = null): TraceProviderAttempt => ({
  spanId: providerLabel, providerId: providerLabel.toLowerCase(), providerLabel, offsetMs: 0, durationMs: 820,
  outcome, error: error === null ? null : { type: "provider_error", message: error }, resultCount: outcome === "error" ? null : 5, results: [],
})

const TRACE = { stages: [], provider: "exa", providerLabel: "Exa", durationMs: 900 } as unknown as TraceDetail

describe("traceStory", () => {
  it("tells who failed first and who answered", () => {
    attempts.list = [attempt("Tavily", "error", "429 rate limit"), attempt("Brave", "error", "boom"), attempt("Exa", "success")]
    expect(traceStory(TRACE)).toBe("Tavily was rate-limited, Brave failed, so Exa answered in 820 ms with 5 results.")
  })

  it("says when nobody answered and when results were merged", () => {
    attempts.list = [attempt("Tavily", "error", "boom")]
    expect(traceStory(TRACE)).toBe("No provider answered: Tavily failed.")
    attempts.list = [attempt("Exa", "success"), attempt("Brave", "success")]
    expect(traceStory(TRACE)).toMatch(/^2 providers answered in parallel/)
  })

  it("says a cache answer called no provider", () => {
    expect(traceStory({ ...TRACE, cacheHitTier: "exact", cacheSavingsUsd: 0.02 } as TraceDetail)).toMatch(/^Answered from the cache in .*, saving \$0\.02, so no provider was called\.$/)
  })
})
