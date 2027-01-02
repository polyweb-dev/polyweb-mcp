import { afterEach, describe, expect, it, vi } from "vitest"
import { decodeProjectUsage, getProjectDashboard, getProjectUsage } from "./usageApi"
import { installFetchStub, ok } from "@/test/fetchMock"
import { PROJECT_ALPHA_ID } from "@/test/accessFixtures"

const PAYLOAD = {
  project_id: PROJECT_ALPHA_ID,
  totals: [
    { provider: "tavily", operation: "search", total_units: "12.5", event_count: 4, unit_kind: "CREDIT" },
    { provider: "brave", operation: "search", total_units: 3, event_count: 3 },
  ],
  recent_usage: [
    {
      provider: "you",
      operation: "fetch",
      units: "1",
      observed_at: "2026-10-30T10:00:00Z",
      latency_ms: 210,
      status: "failure",
      unit_kind: "REQUEST",
      display_unit: "requests",
    },
    { provider: "", operation: "search", units: "1", observed_at: "2026-10-30T10:00:00Z" },
  ],
  generated_at: "2026-10-30T10:00:01Z",
}

describe("usageApi", () => {
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it("decodes decimal strings and numbers, unit kinds, and drops unusable rows", () => {
    const usage = decodeProjectUsage(PAYLOAD)

    expect(usage.projectId).toBe(PROJECT_ALPHA_ID)
    expect(usage.totals).toEqual([
      {
        provider: "tavily", operation: "search", totalUnits: 12.5, eventCount: 4, unitKind: "CREDIT",
        costUsd: null, costEstimated: false, unpricedCount: 4,
      },
      {
        provider: "brave", operation: "search", totalUnits: 3, eventCount: 3, unitKind: null,
        costUsd: null, costEstimated: false, unpricedCount: 3,
      },
    ])
    expect(usage.recent).toEqual([
      {
        provider: "you",
        operation: "fetch",
        units: 1,
        observedAt: "2026-10-30T10:00:00Z",
        latencyMs: 210,
        status: "failure",
        unitKind: "REQUEST",
        displayUnit: "requests",
      },
    ])
  })

  it("decodes reported and estimated costs with the unpriced event count", () => {
    const totals = decodeProjectUsage({
      totals: [
        {
          provider: "brave", operation: "search", total_units: "1", event_count: 1, unit_kind: "REQUEST",
          cost_usd: "0.005", cost_estimated: true, unpriced_event_count: 0,
        },
        {
          provider: "exa", operation: "search", total_units: "0.007", event_count: 1, unit_kind: "USD",
          cost_usd: 0.007, cost_estimated: false, unpriced_event_count: 0,
        },
        {
          provider: "tavily", operation: "search", total_units: "6", event_count: 3, unit_kind: "CREDIT",
          cost_usd: null, cost_estimated: false, unpriced_event_count: 3,
        },
      ],
    }).totals

    expect(totals.map(({ costUsd, costEstimated, unpricedCount }) => ({ costUsd, costEstimated, unpricedCount }))).toEqual([
      { costUsd: 0.005, costEstimated: true, unpricedCount: 0 },
      { costUsd: 0.007, costEstimated: false, unpricedCount: 0 },
      { costUsd: null, costEstimated: false, unpricedCount: 3 },
    ])
  })

  it("keeps a legacy USD row's dollars and counts no unpriced events for USD or free rows", () => {
    const totals = decodeProjectUsage({
      totals: [
        { provider: "exa", operation: "search", total_units: "0.035", event_count: 6, unit_kind: "USD" },
        { provider: "exa", operation: "fetch", total_units: "0.01", event_count: 1, unit_kind: "USD", cost_usd: null },
        { provider: "keenable", operation: "search", total_units: "0", event_count: 2, unit_kind: "FREE" },
      ],
    }).totals

    expect(totals.map(({ costUsd, costEstimated, unpricedCount }) => ({ costUsd, costEstimated, unpricedCount }))).toEqual([
      { costUsd: 0.035, costEstimated: false, unpricedCount: 0 },
      { costUsd: 0.01, costEstimated: false, unpricedCount: 0 },
      { costUsd: null, costEstimated: false, unpricedCount: 0 },
    ])
  })

  it("treats malformed cost fields like absent ones", () => {
    const [total] = decodeProjectUsage({
      totals: [
        {
          provider: "brave", operation: "search", total_units: "2", event_count: 2, unit_kind: "REQUEST",
          cost_usd: "abc", cost_estimated: "yes", unpriced_event_count: -1,
        },
      ],
    }).totals

    expect(total).toMatchObject({ costUsd: null, costEstimated: false, unpricedCount: 2 })
    expect(decodeProjectUsage({
      totals: [{ provider: "brave", operation: "search", event_count: 2, cost_usd: "-0.01", unpriced_event_count: 1.5 }],
    }).totals[0]).toMatchObject({ costUsd: null, unpricedCount: 2 })
  })

  it("decodes windowed summary, rollups and timeline buckets from decimal strings", () => {
    const usage = decodeProjectUsage({
      summary: {
        total_calls: 9, total_cost_usd: "0.0125", total_provider_credits: "38", providers_count: 2,
        cost_estimated: true, unpriced_calls: 3,
      },
      by_provider: [
        { provider: "exa", calls: 6, cost_usd: "0.0125", provider_credits: "0", share_pct: 100, operations: [] },
        { provider: "", calls: 1 },
      ],
      by_operation: [{ operation: "search", calls: 9, cost_usd: "0.0125", provider_credits: "38" }],
      daily_buckets: [
        { date: "2026-12-13", bucket_start: "2026-12-13T00:00:00Z", calls: 4, cost_usd: "abc", provider_credits: 12 },
        { date: "2026-12-14" },
      ],
    })

    expect(usage.summary).toEqual({
      calls: 9,
      costUsd: 0.0125,
      credits: 38,
      costEstimated: true,
      unpricedCalls: 3,
      zeroCreditCalls: 0,
      unknownCreditCalls: 0,
      retryCount: 0,
      pendingMetering: { count: 0, reservedCredits: 0, reservedCostUsd: 0 },
    })
    expect(usage.byProvider).toEqual([
      {
        provider: "exa",
        calls: 6,
        costUsd: 0.0125,
        credits: 0,
        costEstimated: false,
        unpricedCalls: 0,
        zeroCreditCalls: 0,
        unknownCreditCalls: 0,
        retryCount: 0,
        pendingMetering: { count: 0, reservedCredits: 0, reservedCostUsd: 0 },
      },
    ])
    expect(usage.byOperation).toEqual([
      {
        operation: "search",
        calls: 9,
        costUsd: 0.0125,
        credits: 38,
        costEstimated: false,
        unpricedCalls: 0,
        zeroCreditCalls: 0,
        unknownCreditCalls: 0,
        retryCount: 0,
        pendingMetering: { count: 0, reservedCredits: 0, reservedCostUsd: 0 },
      },
    ])
    expect(usage.buckets).toEqual([{ bucketStart: "2026-12-13T00:00:00Z", calls: 4, costUsd: 0, credits: 12 }])
  })

  it("rejects a body that is not an object and defaults a pre-rollup server to empty rollups", () => {
    expect(() => decodeProjectUsage(null)).toThrow()
    const legacy = decodeProjectUsage({})
    expect(legacy.totals).toEqual([])
    expect(legacy.summary).toEqual({
      calls: 0,
      costUsd: 0,
      credits: 0,
      costEstimated: false,
      unpricedCalls: 0,
      zeroCreditCalls: 0,
      unknownCreditCalls: 0,
      retryCount: 0,
      pendingMetering: { count: 0, reservedCredits: 0, reservedCostUsd: 0 },
    })
    expect([legacy.byProvider, legacy.byOperation, legacy.buckets]).toEqual([[], [], []])
  })

  it("reads the project usage and dashboard routes with the window, provider and signal", async () => {
    const stub = installFetchStub(() => ok(PAYLOAD))
    const controller = new AbortController()

    await getProjectUsage(PROJECT_ALPHA_ID, { window: "7d", provider: "exa" }, controller.signal)
    await getProjectUsage(PROJECT_ALPHA_ID, { window: "all", provider: null })
    await getProjectUsage(PROJECT_ALPHA_ID)
    await getProjectDashboard(PROJECT_ALPHA_ID)

    expect(stub.requests.map((req) => req.url)).toEqual([
      `/api/v1/projects/${PROJECT_ALPHA_ID}/usage?window=7d&provider=exa`,
      `/api/v1/projects/${PROJECT_ALPHA_ID}/usage?window=all`,
      `/api/v1/projects/${PROJECT_ALPHA_ID}/usage`,
      `/api/v1/projects/${PROJECT_ALPHA_ID}/dashboard`,
    ])
    expect(stub.requests[0]?.signal).toBe(controller.signal)
  })
})
