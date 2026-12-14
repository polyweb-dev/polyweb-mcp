import React from "react"
import { describe, expect, it, vi, beforeEach } from "vitest"
import { act, renderHook } from "@testing-library/react"
import { Provider } from "react-redux"
import { searchBody, useSearchRunner } from "./useSearchRunner"
import { catalogNameOf } from "@/domains/providers"
import { apiService } from "@/services/api/polywebApi"
import { ApiError } from "@/shared/api/http"
import { makeStore, type AppStore } from "@/store/store"
import { ADMIN_ACCOUNT_ID } from "@/test/authFixtures"
import { PROJECT_ALPHA_ID } from "@/test/accessFixtures"
import { searchResponseFixture } from "@/test/backendFixtures"

vi.mock("@/services/api/polywebApi", () => ({
  apiService: { search: vi.fn() },
}))

/**
 * Project search runner: every body carries the URL project, the server owns
 * provider fallback (no client retry, a Tavily 402 included), and an unmount
 * aborts the request so a late result never lands.
 */

function wrapper(store: AppStore) {
  return function Wrapper({ children }: { children: React.ReactNode }) {
    return React.createElement(Provider, { store, children })
  }
}

function deps() {
  let seq = 0
  return {
    projectId: PROJECT_ALPHA_ID,
    showToast: vi.fn(() => `toast-${++seq}`),
    dismissToast: vi.fn(),
    catalogNameOf,
  }
}

function freshStore(): AppStore {
  return makeStore(ADMIN_ACCOUNT_ID, PROJECT_ALPHA_ID)
}

const searchMock = vi.mocked(apiService.search)

/** The traced shape `apiService.search` resolves with. */
function traced(body: unknown, traceId: string | null = null) {
  return { body, traceId } as never
}

describe("useSearchRunner Tavily 402", () => {
  beforeEach(() => {
    searchMock.mockReset()
  })

  it("fails fast on a Tavily 402 with the backend message and no retry", async () => {
    searchMock.mockRejectedValueOnce(
      new ApiError(402, "Tavily is out of Credits. Wait until reset or upgrade.", {
        detail: "Tavily is out of Credits. Wait until reset or upgrade.",
        provider: "tavily",
      }),
    )
    const args = deps()
    const store = freshStore()
    const { result } = renderHook(() => useSearchRunner(args), { wrapper: wrapper(store) })

    let outcome: unknown
    await act(async () => {
      outcome = await result.current({
        query: "hello",
        providerIds: ["tavily"],
        maxResults: 5,
        timeoutMs: 1000,
      })
    })

    expect(outcome).toBeNull()
    expect(searchMock).toHaveBeenCalledTimes(1)
    expect(args.showToast).toHaveBeenCalledTimes(1)
    expect(store.getState().playground.searchError).toContain("Tavily is out of Credits")
  })

  it("never retries another provider on the client after a failure", async () => {
    searchMock.mockRejectedValueOnce(new ApiError(500, "brave failed", { provider: "brave" }))
    searchMock.mockResolvedValueOnce(traced(searchResponseFixture({ provider: "exa" })))
    const store = freshStore()
    const { result } = renderHook(() => useSearchRunner(deps()), { wrapper: wrapper(store) })

    let outcome: unknown
    await act(async () => {
      outcome = await result.current({
        query: "hello",
        providerIds: ["brave"],
        maxResults: 5,
        timeoutMs: 1000,
      })
    })

    expect(outcome).toBeNull()
    expect(searchMock).toHaveBeenCalledTimes(1)
    expect(store.getState().playground.searchStatus).toBe("failed")
  })
})

describe("useSearchRunner project request", () => {
  beforeEach(() => {
    searchMock.mockReset()
  })

  it("sends the URL project with server-side fallback for every routing mode", () => {
    const base = { query: " hello ", maxResults: 5, timeoutMs: 1000 }
    expect(searchBody(PROJECT_ALPHA_ID, base)).toEqual({
      project_id: PROJECT_ALPHA_ID,
      query: "hello",
      limit: 5,
      language: null,
      country_code: null,
      domains: [],
      routing: { mode: "auto", providers: [], allow_fallback: true },
    })
    expect(searchBody(PROJECT_ALPHA_ID, { ...base, providerIds: ["youcom"] }).routing).toEqual({
      mode: "require",
      providers: ["you"],
      allow_fallback: true,
    })
    expect(
      searchBody(PROJECT_ALPHA_ID, { ...base, providerIds: ["brave", "exa"], fanout: true }),
    ).toMatchObject({
      routing: { mode: "fanout", providers: ["brave", "exa"], allow_fallback: true },
      fanout: true,
    })
  })

  it("stores the mapped response of a successful search", async () => {
    searchMock.mockResolvedValueOnce(traced(searchResponseFixture({ provider: "exa" })))
    const store = freshStore()
    const { result } = renderHook(() => useSearchRunner(deps()), { wrapper: wrapper(store) })

    await act(async () => {
      await result.current({ query: "hello", maxResults: 5, timeoutMs: 1000 })
    })

    expect(searchMock.mock.calls[0]?.[0]).toMatchObject({ project_id: PROJECT_ALPHA_ID })
    expect(store.getState().playground.searchStatus).toBe("succeeded")
    expect(store.getState().playground.activeSearch?.selectedProviderId).toBe("exa")
    expect(store.getState().playground.activeSearch?.traceId).toBeNull()
  })

  it("stores the trace id of the call with the result", async () => {
    const traceId = "4bf92f3577b34da6a3ce929d0e0e4736"
    searchMock.mockResolvedValueOnce(traced(searchResponseFixture({ provider: "exa" }), traceId))
    const store = freshStore()
    const { result } = renderHook(() => useSearchRunner(deps()), { wrapper: wrapper(store) })

    await act(async () => {
      await result.current({ query: "hello", maxResults: 5, timeoutMs: 1000 })
    })

    expect(store.getState().playground.activeSearch?.traceId).toBe(traceId)
  })

  it("aborts the in-flight search on unmount and never dispatches its late result", async () => {
    let resolveSearch: (value: unknown) => void = () => {}
    let signal: AbortSignal | undefined
    searchMock.mockImplementationOnce((_body, requestSignal) => {
      signal = requestSignal
      return new Promise((resolve) => {
        resolveSearch = resolve
      }) as never
    })
    const store = freshStore()
    const args = deps()
    const { result, unmount } = renderHook(() => useSearchRunner(args), {
      wrapper: wrapper(store),
    })

    let pending: Promise<unknown> = Promise.resolve()
    act(() => {
      pending = result.current({ query: "hello", maxResults: 5, timeoutMs: 10_000 })
    })
    expect(store.getState().playground.searchStatus).toBe("loading")

    unmount()
    expect(signal?.aborted).toBe(true)

    const before = store.getState().playground
    await act(async () => {
      resolveSearch(traced(searchResponseFixture({ provider: "exa" })))
      await pending
    })

    expect(store.getState().playground).toBe(before)
    expect(store.getState().playground.activeSearch).toBeNull()
    expect(args.showToast).not.toHaveBeenCalled()
  })

  it("clears stale search results on both caller input (422) and upstream provider (503) failures, then recovers", async () => {
    searchMock.mockResolvedValueOnce(traced(searchResponseFixture({ provider: "you" })))
    searchMock.mockRejectedValueOnce(
      new ApiError(422, "offset is only supported by Brave Web Search", {
        detail: "offset is only supported by Brave Web Search",
        provider: "brave",
        code: "bad_request",
        status_code: null,
      }),
    )
    searchMock.mockResolvedValueOnce(traced(searchResponseFixture({ provider: "exa" })))
    searchMock.mockRejectedValueOnce(
      new ApiError(503, "HTTP 503", {
        detail: "HTTP 503",
        provider: "firecrawl",
        code: "http_error",
        status_code: 503,
      }),
    )
    searchMock.mockResolvedValueOnce(traced(searchResponseFixture({ provider: "tavily" })))
    const args = deps()
    const store = freshStore()
    const { result } = renderHook(() => useSearchRunner(args), { wrapper: wrapper(store) })

    await act(async () => {
      await result.current({ query: "first", providerIds: ["youcom"], maxResults: 500, timeoutMs: 1000 })
    })
    expect(searchMock.mock.calls[0]?.[0]).toMatchObject({
      limit: 100,
      routing: { mode: "require", providers: ["you"], allow_fallback: true },
    })
    expect(store.getState().playground.activeSearch?.selectedProviderId).toBe("youcom")

    // Caller input failure (422 bad_request) must clear stale results and preserve the descriptive reason.
    await act(async () => {
      await result.current({ query: "invalid brave option", providerIds: ["brave"], maxResults: 6, timeoutMs: 1000 })
    })
    expect(store.getState().playground.activeSearch).toBeNull()
    expect(store.getState().playground.searchError).toBe("offset is only supported by Brave Web Search")
    expect(args.showToast).toHaveBeenLastCalledWith("offset is only supported by Brave Web Search", "error")
    expect(store.getState().playground.searchStatus).toBe("failed")

    // Subsequent successful search dismisses the stale 422 error toast and populates fresh results cleanly.
    await act(async () => {
      await result.current({ query: "recovered", maxResults: 6, timeoutMs: 1000 })
    })
    expect(args.dismissToast).toHaveBeenCalledWith("toast-1")
    expect(store.getState().playground.activeSearch?.selectedProviderId).toBe("exa")
    expect(store.getState().playground.searchError).toBeNull()

    // Upstream provider failure (503) clears stale results and formats opaque HTTP 503 with the provider name.
    await act(async () => {
      await result.current({ query: "firecrawl outage", providerIds: ["firecrawl"], maxResults: 6, timeoutMs: 1000 })
    })
    const expected503 =
      "Firecrawl is temporarily unavailable (HTTP 503). Try again or choose another provider."
    expect(store.getState().playground.activeSearch).toBeNull()
    expect(store.getState().playground.searchError).toBe(expected503)
    expect(args.showToast).toHaveBeenLastCalledWith(expected503, "error")
    expect(store.getState().playground.searchStatus).toBe("failed")

    // Recovery after provider failure dismisses the stale 503 error toast and restores fresh results.
    await act(async () => {
      await result.current({ query: "final recovery", maxResults: 6, timeoutMs: 1000 })
    })
    expect(args.dismissToast).toHaveBeenCalledWith("toast-2")
    expect(store.getState().playground.activeSearch?.selectedProviderId).toBe("tavily")
    expect(store.getState().playground.searchError).toBeNull()
    expect(store.getState().playground.searchStatus).toBe("succeeded")
  })

  it("reports a timeout as a friendly error instead of a silent cancel", async () => {
    searchMock.mockImplementationOnce(
      (_body, signal) =>
        new Promise((_resolve, reject) => {
          signal?.addEventListener("abort", () => {
            reject(new DOMException("The operation was aborted due to timeout", "TimeoutError"))
          })
        }) as never,
    )
    const store = freshStore()
    const { result } = renderHook(() => useSearchRunner(deps()), { wrapper: wrapper(store) })

    await act(async () => {
      await result.current({ query: "hung query", maxResults: 6, timeoutMs: 20 })
    })

    expect(store.getState().playground.searchStatus).toBe("failed")
    expect(store.getState().playground.searchError).toMatch(/timed out|timeout/i)
    expect(store.getState().playground.searchError).not.toMatch(/was aborted|AbortError|DOMException/i)
  })

  it("wires cache_mode on searchBody and translates 504 cache_only_miss cleanly", async () => {
    const base = { query: "cached query", maxResults: 5, timeoutMs: 1000 }
    expect("cache_mode" in searchBody(PROJECT_ALPHA_ID, base)).toBe(false)
    expect(searchBody(PROJECT_ALPHA_ID, { ...base, cacheMode: "cached" }).cache_mode).toBe("cached")

    searchMock.mockResolvedValueOnce(traced(searchResponseFixture({ provider: "exa" })))
    searchMock.mockRejectedValueOnce(new ApiError(504, "No cached result", { code: "cache_only_miss", bypass_reason: "cache_miss" }))
    const args = deps()
    const store = freshStore()
    const { result } = renderHook(() => useSearchRunner(args), { wrapper: wrapper(store) })
    await act(async () => { await result.current({ ...base, query: "warm query" }) })
    expect(store.getState().playground.activeSearch).not.toBeNull()
    await act(async () => { await result.current({ ...base, cacheMode: "cached" }) })
    expect(store.getState().playground.activeSearch).toBeNull()
    expect(args.showToast).not.toHaveBeenCalled()
    expect(store.getState().playground.searchError).toBe(
      "Not in cache. Switch cache mode to Auto or Live to fetch upstream"
    )

    searchMock.mockRejectedValueOnce(new ApiError(504, "Bypassed", { code: "cache_only_miss", bypass_reason: "compliance:zdr" }))
    await act(async () => { await result.current({ ...base, cacheMode: "cached" }) })
    expect(args.showToast).not.toHaveBeenCalled()
    expect(store.getState().playground.searchError).toBe(
      "Cache bypassed. Zero data retention. Switch cache mode to Live to fetch upstream"
    )
  })
})
