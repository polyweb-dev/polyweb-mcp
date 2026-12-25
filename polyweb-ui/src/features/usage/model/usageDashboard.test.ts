import { describe, expect, it } from "vitest"
import type { CacheMetricsSnapshot } from "@/domains/cache"
import type { ProjectUsage } from "@/domains/usage"
import { bucketLabel, dashboardView, formatMetric, headlineDetail, joinBuckets, rankByMetric, shareBarWidth, timelinePoints } from "./usageDashboard"

const EMPTY_PENDING = { count: 0, reservedCredits: 0, reservedCostUsd: 0 }
const SUMMARY = {
  calls: 19, costUsd: 0.08, credits: 12, costEstimated: true, unpricedCalls: 1,
  zeroCreditCalls: 0, unknownCreditCalls: 0, retryCount: 0, pendingMetering: EMPTY_PENDING,
}
const cacheBucket = (bucketStart: string, hits: number, savingsUsd: number) => ({ bucketStart, hits, misses: 1, savingsUsd })

describe("usageDashboard", () => {
  it("formats each metric and says what else the window holds", () => {
    expect([formatMetric(0.1 + 0.2, "cost"), formatMetric(5268.73, "cost"), formatMetric(1234, "calls"), formatMetric(12.5, "credits")])
      .toEqual(["$0.30", "$5,268.73", "1,234", "12.5"])
    expect(headlineDetail(SUMMARY, 3, "cost")).toBe("19 live calls, 3 providers, partly estimated from catalog prices, 1 call without a known price")
    expect(headlineDetail({ ...SUMMARY, calls: 1 }, 1, "calls")).toBe("1 live call, 1 provider, $0.08 spent")
  })

  it("joins usage and cache buckets on their start instant, oldest first, ignoring invalid timestamps", () => {
    const joined = joinBuckets(
      [
        { bucketStart: "2026-12-14T00:00:00Z", calls: 4, costUsd: 0.02, credits: 6 },
        { bucketStart: "2026-12-13T00:00:00Z", calls: 2, costUsd: 0.01, credits: 0 },
        { bucketStart: "not-a-timestamp", calls: 99, costUsd: 9, credits: 9 },
      ],
      [cacheBucket("2026-12-14T00:00:00+00:00", 12, 0.04), cacheBucket("2026-12-12T00:00:00Z", 3, 0.01)],
    )
    expect(joined.map((b) => [b.bucketStart, b.calls, b.hits])).toEqual([
      ["2026-12-12T00:00:00Z", 0, 3], ["2026-12-13T00:00:00Z", 2, 0], ["2026-12-14T00:00:00Z", 4, 12],
    ])
    expect(timelinePoints(joined, "calls").map((p) => [p.paid, p.cached])).toEqual([[0, 3], [2, 0], [4, 12]])
    expect(timelinePoints(joined, "cost").map((p) => [p.paid, p.cached])).toEqual([[0, 0.01], [0.01, 0], [0.02, 0.04]])
    expect(timelinePoints(joined, "credits").map((p) => [p.paid, p.cached])).toEqual([[0, 0], [0, 0], [6, 0]])
  })

  it("ranks rows by the active metric, then calls, then name, and sizes share bars", () => {
    const rows = [
      { name: "b", calls: 3, costUsd: 0.5, credits: 0 }, { name: "a", calls: 3, costUsd: 0.5, credits: 0 },
      { name: "c", calls: 9, costUsd: 0.1, credits: 4 }, { name: "d", calls: 5, costUsd: 0.5, credits: 0 },
    ]
    const ranked = (pick: (row: (typeof rows)[number]) => number) => rankByMetric(rows, pick, (row) => row.name).map((row) => row.name)
    expect(ranked((row) => row.costUsd)).toEqual(["d", "a", "b", "c"])
    expect(ranked((row) => row.calls)).toEqual(["c", "d", "a", "b"])
    expect(ranked((row) => row.credits)).toEqual(["c", "d", "a", "b"])
    expect(rows.map((row) => row.name)).toEqual(["b", "a", "c", "d"])
    expect([shareBarWidth(0), shareBarWidth(-1), shareBarWidth(0.001), shareBarWidth(0.5625), shareBarWidth(1.2)]).toEqual(["0%", "0%", "1%", "56.25%", "100%"])
  })

  it("labels UTC days and local hours", () => {
    expect(bucketLabel("2026-12-13T00:00:00Z", false)).toBe("Dec 13")
    expect(bucketLabel("2026-12-13T10:00:00Z", true)).toMatch(/^Dec 1[234], \d{1,2} (AM|PM)$/)
    expect(bucketLabel("not a date", false)).toBe("not a date")
  })

  it("leaves project-wide cache figures out while one provider is selected and keeps that provider listed", () => {
    const usage: ProjectUsage = {
      projectId: "p", totals: [], recent: [], generatedAt: "", summary: SUMMARY,
      byProvider: [{
        provider: "exa", calls: 1, costUsd: 0, credits: 0, costEstimated: false,
        unpricedCalls: 0, zeroCreditCalls: 0, unknownCreditCalls: 0, retryCount: 0, pendingMetering: EMPTY_PENDING,
      }], byOperation: [], buckets: [],
    }
    // Only the timeline of the cache snapshot feeds the view.
    const cache = { timeline: [cacheBucket("2026-12-13T00:00:00Z", 2, 0)] } as unknown as CacheMetricsSnapshot
    const all = dashboardView({ usage, cache: { status: "ready", data: cache }, order: undefined, provider: null })
    expect(all.cache).toBe(cache)
    expect(all.cacheState).toEqual({ status: "ready", data: cache })
    expect(all.buckets.map((b) => b.hits)).toEqual([2])
    expect(all.providerOptions.map((o) => o.label)).toEqual(["All providers", "Exa"])
    const filtered = dashboardView({ usage: null, cache: { status: "ready", data: cache }, order: undefined, provider: "tavily" })
    expect(filtered.cache).toBeNull()
    expect(filtered.cacheState).toEqual({ status: "omitted" })
    expect(filtered.buckets).toEqual([])
    expect(filtered.providerOptions.map((o) => o.value)).toEqual(["all", "tavily"])
  })
})
