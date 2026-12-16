import { renderHook, waitFor } from "@testing-library/react"
import { beforeEach, describe, expect, it, vi } from "vitest"
import { resetSharedProviderPrices } from "./sharedProviderPrices"
import { useFreeProvider } from "./useFreeProvider"

const mocks = vi.hoisted(() => ({ prices: vi.fn() }))
vi.mock("../api/providerPricesApi", () => ({ getProviderPrices: mocks.prices }))

beforeEach(() => {
  resetSharedProviderPrices()
  mocks.prices.mockReset().mockResolvedValue([
    { providerType: "tinyfish", free: true }, { providerType: "keenable", free: true },
    { providerType: "brave", free: false }, { providerType: "you", free: false },
    { providerType: "tavily", free: false },
  ])
})

describe("useFreeProvider", () => {
  it.each([
    ["tinyfish", true], ["brave", false], ["exa", false],
  ])("reads the price-only catalog for %s without system permissions", async (provider, free) => {
    const { result } = renderHook(() => useFreeProvider(provider))
    await waitFor(() => expect(mocks.prices).toHaveBeenCalled())
    await waitFor(() => expect(result.current).toBe(free))
  })

  it("keeps unknown prices non-free when the catalog read fails", async () => {
    mocks.prices.mockRejectedValue(new Error("unavailable"))
    const { result } = renderHook(() => useFreeProvider("tinyfish"))
    await waitFor(() => expect(mocks.prices).toHaveBeenCalled())
    expect(result.current).toBe(false)
  })

  it("deduplicates /api/v1/provider-prices fetches across multiple concurrent provider rows", async () => {
    const providers = ["exa", "firecrawl", "keenable", "parallel", "serper", "tavily", "tinyfish", "you"]
    const hooks = providers.map((provider) => renderHook(() => useFreeProvider(provider)))
    await waitFor(() => {
      for (const hook of hooks) expect(typeof hook.result.current).toBe("boolean")
      expect(hooks[2]?.result.current).toBe(true)
    })
    expect(mocks.prices).toHaveBeenCalledTimes(1)
  })
})
