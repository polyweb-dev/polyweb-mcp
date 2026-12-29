import { afterEach, describe, expect, it, vi } from "vitest"
import { act, render, screen } from "@testing-library/react"
import { MemoryRouter } from "react-router"
import { deferred } from "@/test/fetchMock"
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

  it("shows 30-day estimated avoided spend with the calls avoided and invoice disclaimer", async () => {
    api.getProjectCacheMetrics.mockResolvedValue({ ...METRICS, unpricedHits: 2 })
    render(<MemoryRouter><CacheSavingsHeadline accountId="a" projectId="p1" enabled canViewUsage /></MemoryRouter>)
    const headline = await screen.findByRole("region", { name: "Estimated savings" })
    expect(headline).toHaveTextContent("Estimated ~$1.25 in avoided provider spend over the last 30 days")
    expect(headline).toHaveTextContent("4 provider calls avoided")
    expect(headline).toHaveTextContent("2 unpriced")
    expect(headline).toHaveTextContent("Not an invoice reduction")
    expect(api.getProjectCacheMetrics).toHaveBeenCalledWith("p1", "30d", expect.anything())
    expect(screen.getByRole("link", { name: "See cache details" })).toHaveAttribute("href", "/p/p1/usage?window=30d#usage-cache")
  })

  it("says call, not calls, when one call was avoided", async () => {
    api.getProjectCacheMetrics.mockResolvedValue({ ...METRICS, quotaCallsAvoided: 1 })
    render(<MemoryRouter><CacheSavingsHeadline accountId="a" projectId="p1" enabled canViewUsage /></MemoryRouter>)
    expect(await screen.findByRole("region", { name: "Estimated savings" })).toHaveTextContent("1 provider call avoided")
  })

  it("stays hidden with nothing saved or without permission", async () => {
    const metrics = deferred<typeof METRICS>()
    api.getProjectCacheMetrics.mockReturnValue(metrics.promise)
    const { unmount } = render(<MemoryRouter><CacheSavingsHeadline accountId="a" projectId="p1" enabled canViewUsage /></MemoryRouter>)
    // Settle the load inside act, so the ready state has rendered before the absence check.
    await act(async () => metrics.resolve({ ...METRICS, estimatedSavingsUsd: 0 }))
    expect(screen.queryByRole("region", { name: "Estimated savings" })).toBeNull()
    unmount()
    render(<MemoryRouter><CacheSavingsHeadline accountId="a" projectId="p1" enabled={false} canViewUsage /></MemoryRouter>)
    expect(api.getProjectCacheMetrics).toHaveBeenCalledTimes(1)
  })
})
