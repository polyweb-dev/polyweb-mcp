import React from "react"
import { describe, expect, it, vi, beforeEach } from "vitest"
import { act, renderHook } from "@testing-library/react"
import { Provider } from "react-redux"
import { fetchBody, useFetchRunner } from "./useFetchRunner"
import { catalogNameOf } from "@/domains/providers"
import { apiService } from "@/services/api/polywebApi"
import { ApiError } from "@/shared/api/http"
import { makeStore, type AppStore } from "@/store/store"
import { ADMIN_ACCOUNT_ID } from "@/test/authFixtures"
import { PROJECT_ALPHA_ID } from "@/test/accessFixtures"
import { fetchResponseFixture } from "@/test/backendFixtures"

vi.mock("@/services/api/polywebApi", () => ({
  apiService: { fetchDoc: vi.fn() },
}))

function wrapper(store: AppStore) {
  return function Wrapper({ children }: { children: React.ReactNode }) {
    return React.createElement(Provider, { store, children })
  }
}

const fetchMock = vi.mocked(apiService.fetchDoc)

describe("useFetchRunner project request", () => {
  beforeEach(() => {
    fetchMock.mockReset()
  })

  it("sends the URL project with server-side fallback", () => {
    const request = { url: " https://example.com ", format: "markdown" as const, timeoutMs: 1000 }
    expect(fetchBody(PROJECT_ALPHA_ID, request)).toEqual({
      project_id: PROJECT_ALPHA_ID,
      url: "https://example.com",
      max_chars: null,
      routing: { mode: "auto", providers: [], allow_fallback: true },
    })
    expect(fetchBody(PROJECT_ALPHA_ID, { ...request, providerId: "youcom" }).routing).toEqual({
      mode: "require",
      providers: ["you"],
      allow_fallback: true,
    })
  })

  it("publishes fetch loading, then the mapped document, through the store", async () => {
    let resolveFetch: (value: unknown) => void = () => {}
    fetchMock.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveFetch = resolve
        }) as never
    )
    const store = makeStore(ADMIN_ACCOUNT_ID, PROJECT_ALPHA_ID)
    const { result } = renderHook(
      () => useFetchRunner({ projectId: PROJECT_ALPHA_ID, showToast: vi.fn() }),
      { wrapper: wrapper(store) }
    )

    let pending: Promise<unknown> = Promise.resolve()
    act(() => {
      pending = result.current({ url: "https://example.com", format: "markdown", timeoutMs: 1000 })
    })
    expect(store.getState().playground.fetchStatus).toBe("loading")

    await act(async () => {
      resolveFetch({ body: fetchResponseFixture(), traceId: "a".repeat(32) })
      await pending
    })
    expect(store.getState().playground.fetchStatus).toBe("succeeded")
    expect(store.getState().playground.activeFetch?.document.url).toBeTruthy()
    expect(store.getState().playground.activeFetch?.traceId).toBe("a".repeat(32))
  })

  it("shows the backend message once on failure", async () => {
    fetchMock.mockRejectedValueOnce(new ApiError(403, "Missing fetch.execute", null))
    const store = makeStore(ADMIN_ACCOUNT_ID, PROJECT_ALPHA_ID)
    const showToast = vi.fn()
    const { result } = renderHook(() => useFetchRunner({ projectId: PROJECT_ALPHA_ID, showToast }), {
      wrapper: wrapper(store),
    })

    await act(async () => {
      await result.current({ url: "https://example.com", format: "markdown", timeoutMs: 1000 })
    })

    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(showToast).toHaveBeenCalledWith("Missing fetch.execute", "error")
    expect(store.getState().playground.fetchError).toBe("Missing fetch.execute")
  })

  it("aborts the in-flight fetch on unmount and never dispatches its late result", async () => {
    let resolveFetch: (value: unknown) => void = () => {}
    let signal: AbortSignal | undefined
    fetchMock.mockImplementationOnce((_body, requestSignal) => {
      signal = requestSignal
      return new Promise((resolve) => {
        resolveFetch = resolve
      }) as never
    })
    const store = makeStore(ADMIN_ACCOUNT_ID, PROJECT_ALPHA_ID)
    const { result, unmount } = renderHook(
      () => useFetchRunner({ projectId: PROJECT_ALPHA_ID, showToast: vi.fn() }),
      { wrapper: wrapper(store) }
    )

    let pending: Promise<unknown> = Promise.resolve()
    act(() => {
      pending = result.current({ url: "https://example.com", format: "markdown", timeoutMs: 10_000 })
    })
    unmount()
    expect(signal?.aborted).toBe(true)

    const before = store.getState().playground
    await act(async () => {
      resolveFetch({ body: fetchResponseFixture(), traceId: null })
      await pending
    })
    expect(store.getState().playground).toBe(before)
    expect(store.getState().playground.activeFetch).toBeNull()
  })

  it("wires cache_mode on fetchBody and translates 504 cache_only_miss cleanly", async () => {
    const base = { url: "https://example.com", format: "markdown" as const, timeoutMs: 1000 }
    expect("cache_mode" in fetchBody(PROJECT_ALPHA_ID, base)).toBe(false)
    expect(fetchBody(PROJECT_ALPHA_ID, { ...base, cacheMode: "live" }).cache_mode).toBe("live")

    fetchMock.mockRejectedValueOnce(new ApiError(504, "No cached doc", { code: "cache_only_miss" }))
    const showToast = vi.fn()
    const store = makeStore(ADMIN_ACCOUNT_ID, PROJECT_ALPHA_ID)
    const { result } = renderHook(
      () => useFetchRunner({ projectId: PROJECT_ALPHA_ID, showToast }),
      { wrapper: wrapper(store) }
    )
    await act(async () => { await result.current({ ...base, cacheMode: "cached" }) })
    expect(showToast).not.toHaveBeenCalled()
    expect(store.getState().playground.fetchError).toBe(
      "Not in cache. Switch cache mode to Auto or Live to fetch upstream"
    )

    fetchMock.mockRejectedValueOnce(new ApiError(504, "Disabled", { detail: { code: "cache_only_miss", bypass_reason: "cache_disabled" } }))
    await act(async () => { await result.current({ ...base, cacheMode: "cached" }) })
    expect(showToast).not.toHaveBeenCalled()
    expect(store.getState().playground.fetchError).toBe(
      "Cache bypassed. Caching is disabled for this project. Switch cache mode to Live to fetch upstream"
    )
  })

  it("formats opaque 502 provider errors with the provider name and dismisses stale error toasts on retry", async () => {
    fetchMock.mockRejectedValueOnce(
      new ApiError(502, "HTTP 502", {
        detail: "HTTP 502",
        provider: "firecrawl",
        code: "http_error",
        status_code: 502,
      })
    )
    fetchMock.mockResolvedValueOnce({ body: fetchResponseFixture(), traceId: null } as never)
    const showToast = vi.fn(() => "toast-fetch-1")
    const dismissToast = vi.fn()
    const store = makeStore(ADMIN_ACCOUNT_ID, PROJECT_ALPHA_ID)
    const { result } = renderHook(
      () =>
        useFetchRunner({
          projectId: PROJECT_ALPHA_ID,
          showToast,
          dismissToast,
          catalogNameOf,
        }),
      { wrapper: wrapper(store) }
    )

    await act(async () => {
      await result.current({ url: "https://example.com", format: "markdown", timeoutMs: 1000 })
    })
    const expected =
      "Firecrawl returned an upstream error (HTTP 502). Try again or choose another provider."
    expect(store.getState().playground.fetchError).toBe(expected)
    expect(showToast).toHaveBeenCalledWith(expected, "error")

    await act(async () => {
      await result.current({ url: "https://example.com", format: "markdown", timeoutMs: 1000 })
    })
    expect(dismissToast).toHaveBeenCalledWith("toast-fetch-1")
    expect(store.getState().playground.fetchStatus).toBe("succeeded")
  })
})
