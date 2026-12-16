import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { loadSharedProviderPrices, PROVIDER_PRICES_TTL_MS, resetSharedProviderPrices } from "./sharedProviderPrices"

const mocks = vi.hoisted(() => ({ prices: vi.fn() }))
vi.mock("../api/providerPricesApi", () => ({ getProviderPrices: mocks.prices }))

const CATALOG = [{ providerType: "tinyfish", free: true }]

beforeEach(() => {
  resetSharedProviderPrices()
  mocks.prices.mockReset().mockResolvedValue(CATALOG)
})

afterEach(() => {
  vi.useRealTimers()
})

describe("loadSharedProviderPrices", () => {
  it("sends one request for concurrent callers and reuses the answer", async () => {
    const answers = await Promise.all([loadSharedProviderPrices(), loadSharedProviderPrices(), loadSharedProviderPrices()])
    expect(answers).toEqual([CATALOG, CATALOG, CATALOG])
    await loadSharedProviderPrices()
    expect(mocks.prices).toHaveBeenCalledTimes(1)
  })

  it("lets one caller abort without cancelling the request for the others", async () => {
    const first = new AbortController()
    const aborted = loadSharedProviderPrices(first.signal)
    const kept = loadSharedProviderPrices(new AbortController().signal)
    first.abort()
    await expect(aborted).rejects.toMatchObject({ name: "AbortError" })
    await expect(kept).resolves.toEqual(CATALOG)
    expect(mocks.prices).toHaveBeenCalledTimes(1)
  })

  it("does not cache a failed read", async () => {
    mocks.prices.mockRejectedValueOnce(new Error("unavailable"))
    await expect(loadSharedProviderPrices()).rejects.toThrow("unavailable")
    await expect(loadSharedProviderPrices()).resolves.toEqual(CATALOG)
    expect(mocks.prices).toHaveBeenCalledTimes(2)
  })

  it("reads the catalog again once the answer is older than the TTL", async () => {
    vi.useFakeTimers({ toFake: ["Date"] })
    await loadSharedProviderPrices()
    vi.setSystemTime(Date.now() + PROVIDER_PRICES_TTL_MS + 1)
    await loadSharedProviderPrices()
    expect(mocks.prices).toHaveBeenCalledTimes(2)
  })
})
