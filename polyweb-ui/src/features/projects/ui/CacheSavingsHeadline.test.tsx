import { afterEach, describe, expect, it, vi } from "vitest"
import { render, screen } from "@testing-library/react"
import { MemoryRouter } from "react-router"
import { CacheSavingsHeadline } from "./CacheSavingsHeadline"

const api = vi.hoisted(() => ({ getProjectCacheMetrics: vi.fn() }))
vi.mock("@/domains/cache", async (importOriginal) => ({ ...await importOriginal<typeof import("@/domains/cache")>(), ...api }))

const METRICS = {
  totalLookups: 10, totalHits: 4, totalMisses: 6, totalBypasses: 0, hitRate: 0.4, hitsByTier: {},
  estimatedSavingsUsd: 1.25, quotaCallsAvoided: 4, avgHitLatencyMs: 10, avgMissLatencyMs: 50,
  speedupFactor: 5, storageEntries: 4, storageBytes: 100,
}

describe("CacheSavingsHeadline", () => {
  afterEach(() => vi.clearAllMocks())

  it("shows 30-day cache savings with the calls avoided", async () => {
    api.getProjectCacheMetrics.mockResolvedValue(METRICS)
    render(<MemoryRouter><CacheSavingsHeadline accountId="a" projectId="p1" enabled /></MemoryRouter>)
    const headline = await screen.findByRole("region", { name: "Savings" })
    expect(headline).toHaveTextContent("The cache saved this project $1.25 in the last 30 days")
    expect(headline).toHaveTextContent("4 provider calls avoided")
    expect(api.getProjectCacheMetrics).toHaveBeenCalledWith("p1", 720, expect.anything())
  })

  it("says call, not calls, when one call was avoided", async () => {
    api.getProjectCacheMetrics.mockResolvedValue({ ...METRICS, quotaCallsAvoided: 1 })
    render(<MemoryRouter><CacheSavingsHeadline accountId="a" projectId="p1" enabled /></MemoryRouter>)
    expect(await screen.findByRole("region", { name: "Savings" })).toHaveTextContent("1 provider call avoided")
  })

  it("stays hidden with nothing saved or without permission", async () => {
    api.getProjectCacheMetrics.mockResolvedValue({ ...METRICS, estimatedSavingsUsd: 0 })
    const { unmount } = render(<MemoryRouter><CacheSavingsHeadline accountId="a" projectId="p1" enabled /></MemoryRouter>)
    await Promise.resolve()
    expect(screen.queryByRole("region", { name: "Savings" })).toBeNull()
    unmount()
    render(<MemoryRouter><CacheSavingsHeadline accountId="a" projectId="p1" enabled={false} /></MemoryRouter>)
    expect(api.getProjectCacheMetrics).toHaveBeenCalledTimes(1)
  })
})
