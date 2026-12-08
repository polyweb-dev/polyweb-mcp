import { act, renderHook, waitFor } from "@testing-library/react"
import { afterEach, describe, expect, it, vi } from "vitest"
import type { ProviderAuthLimits, ProviderLimits, UsdGrantPayload } from "@/domains/dashboard"
import { apiService } from "@/services/api/polywebApi"
import { ApiError } from "@/shared/api/http"
import * as budgetApi from "./budgetApi"
import { useProviderLimits, type ProviderLimitsInput } from "./useProviderLimits"

function authEntry(auth_mode: "keyed" | "keyless" = "keyed"): ProviderAuthLimits {
  return {
    auth_mode,
    transport_available: true,
    search: null,
    fetch: null,
    free_tiers: [],
    paid_tiers: [],
    unknown_tiers: [],
    tier_split_known: true,
    aggregate_pool: null,
    usd_views: [],
    rate_progress: [],
    grants: null,
    detail: null,
  }
}

function makeLimits(overrides: Partial<ProviderLimits> = {}): ProviderLimits {
  return {
    provider: "sample",
    active_auth_mode: "keyed",
    auths: [authEntry("keyed")],
    documented_keyless_operations: [],
    version: 1,
    generated_at: "2026-11-08T10:00:00Z",
    ...overrides,
  }
}

function historyEvent(id: string) {
  return {
    event_id: id,
    provider: "sample",
    auth_mode: "keyed",
    operation: "search",
    pool_id: "sample:keyed:usd",
    observed_at: "2026-11-08T10:01:00Z",
    source: "local",
    reason: "local_success",
    old_native: "10",
    new_native: "9",
    old_usd: "10",
    new_usd: "9",
    debit_usd: "1",
    native_debit: "1",
    actual_usd: null,
    confidence: "observed",
    local_attempt_id: null,
    detail: {},
  }
}

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

function renderController(initial: Partial<ProviderLimitsInput> = {}) {
  const refreshDashboard = initial.refreshDashboard ?? vi.fn(() => Promise.resolve())
  const base: ProviderLimitsInput = {
    providerId: initial.providerId ?? "sample",
    limits: initial.limits ?? makeLimits(),
    refreshDashboard,
    historyOpen: initial.historyOpen ?? false,
  }
  const hook = renderHook((props: ProviderLimitsInput) => useProviderLimits(props), {
    initialProps: base,
  })
  return { refreshDashboard, ...hook }
}

afterEach(() => {
  vi.restoreAllMocks()
  vi.useRealTimers()
})

describe("useProviderLimits refresh outcomes", () => {
  it("never claims an update when a refresh joins a running lease", async () => {
    vi.spyOn(apiService, "syncProviderLimits").mockResolvedValue({ status: "skipped", reason: "lease_held" })
    const { result } = renderController()
    await act(() => result.current.syncNow())
    expect(result.current.syncNote).toBe("Refresh already in progress")
    expect(result.current.updatedAt).toBeNull()
    expect(result.current.syncing).toBe(false)
    expect(result.current.refreshSkipped).toBe(false)
    expect(result.current.needsCredential).toBe(false)
  })

  it("tracks syncing state, records an update after sync + dashboard refresh, and triggers history reload", async () => {
    const syncRequest = deferred<{ status: string }>()
    vi.spyOn(apiService, "syncProviderLimits").mockReturnValue(syncRequest.promise)
    const historySpy = vi
      .spyOn(apiService, "getLimitHistory")
      .mockResolvedValue({ events: [historyEvent("evt-1")], next_cursor: null })

    const { result, refreshDashboard } = renderController({ historyOpen: true })
    await waitFor(() => expect(result.current.historyLoading).toBe(false))
    expect(historySpy).toHaveBeenCalledTimes(1)

    let pending!: Promise<void>
    act(() => {
      pending = result.current.syncNow()
    })
    expect(result.current.syncing).toBe(true)

    await act(async () => {
      syncRequest.resolve({ status: "synced" })
      await pending
    })
    expect(result.current.syncing).toBe(false)
    expect(result.current.syncNote).toBe("Updated")
    expect(result.current.updatedAt).toEqual(expect.any(Number))
    expect(refreshDashboard).toHaveBeenCalledOnce()
    await waitFor(() => expect(historySpy).toHaveBeenCalledTimes(2))
  })

  it("maps no_usage_endpoint and no_credential skip flags", async () => {
    const syncSpy = vi.spyOn(apiService, "syncProviderLimits")
    const { result } = renderController()

    syncSpy.mockResolvedValueOnce({ status: "skipped", reason: "no_usage_endpoint" })
    await act(() => result.current.syncNow())
    expect(result.current.refreshSkipped).toBe(true)
    expect(result.current.needsCredential).toBe(false)
    expect(result.current.syncNote).toBe("This provider does not report usage")

    syncSpy.mockResolvedValueOnce({ status: "skipped", reason: "no_credential" })
    await act(() => result.current.syncNow())
    expect(result.current.refreshSkipped).toBe(false)
    expect(result.current.needsCredential).toBe(true)
    expect(result.current.syncNote).toBe("Add a system key to see usage")
  })

  it("resolves a hung refresh with a timeout and no update time", async () => {
    vi.useFakeTimers()
    vi.spyOn(apiService, "syncProviderLimits").mockImplementation(() => new Promise(() => {}))
    const { result } = renderController()
    await act(async () => {
      const pending = result.current.syncNow()
      await vi.advanceTimersByTimeAsync(20_001)
      await pending
    })
    expect(result.current.syncing).toBe(false)
    expect(result.current.updatedAt).toBeNull()
    expect(result.current.syncNote).toBe("Refresh failed")
  })
})

describe("useProviderLimits reload and grant saves", () => {
  const grantPayload: UsdGrantPayload = {
    version: 1,
    auth_mode: "keyed",
    period: "month",
    search_usd: "10.00",
    fetch_usd: "5.00",
  }

  it("reloads the dashboard and refetches open limit history", async () => {
    const historySpy = vi
      .spyOn(apiService, "getLimitHistory")
      .mockResolvedValue({ events: [historyEvent("evt-1")], next_cursor: null })
    const { result, refreshDashboard } = renderController({ historyOpen: true })
    await waitFor(() => expect(result.current.historyLoading).toBe(false))
    expect(historySpy).toHaveBeenCalledTimes(1)

    await act(() => result.current.reload())
    expect(refreshDashboard).toHaveBeenCalledOnce()
    await waitFor(() => expect(historySpy).toHaveBeenCalledTimes(2))
  })

  it("saves a grant, refreshes dashboard, clears error flags, and reloads history", async () => {
    const saveRequest = deferred<unknown>()
    const saveSpy = vi.spyOn(budgetApi, "saveBudget").mockReturnValue(saveRequest.promise)
    const historySpy = vi
      .spyOn(apiService, "getLimitHistory")
      .mockResolvedValue({ events: [historyEvent("evt-1")], next_cursor: null })

    const { result, refreshDashboard } = renderController({ providerId: "youcom", historyOpen: true })
    await waitFor(() => expect(result.current.historyLoading).toBe(false))
    expect(result.current.staleVersion).toBe(false)

    let outcome!: Promise<boolean>
    act(() => {
      outcome = result.current.saveGrant(grantPayload)
    })
    expect(result.current.saving).toBe(true)
    expect(result.current.saveError).toBeNull()
    expect(result.current.staleVersion).toBe(false)

    let saved = false
    await act(async () => {
      saveRequest.resolve({ ok: true })
      saved = await outcome
    })
    expect(saved).toBe(true)
    expect(saveSpy).toHaveBeenCalledWith("you", grantPayload)
    expect(refreshDashboard).toHaveBeenCalledOnce()
    expect(result.current.saving).toBe(false)
    expect(result.current.saveError).toBeNull()
    expect(result.current.staleVersion).toBe(false)
    await waitFor(() => expect(historySpy).toHaveBeenCalledTimes(2))
  })

  it("marks stale version on HTTP 409 and falls back to a default message on non-Error failures", async () => {
    const saveSpy = vi.spyOn(budgetApi, "saveBudget")
    const { result } = renderController()

    saveSpy.mockRejectedValueOnce(new ApiError(409, "conflict", null))
    let saved = true
    await act(async () => {
      saved = await result.current.saveGrant(grantPayload)
    })
    expect(saved).toBe(false)
    expect(result.current.saving).toBe(false)
    expect(result.current.staleVersion).toBe(true)
    expect(result.current.saveError).toBe(
      "The server holds a newer version of this record. Reload the limits and try again.",
    )

    saveSpy.mockRejectedValueOnce("unexpected")
    await act(async () => {
      saved = await result.current.saveGrant(grantPayload)
    })
    expect(saved).toBe(false)
    expect(result.current.saving).toBe(false)
    expect(result.current.staleVersion).toBe(false)
    expect(result.current.saveError).toBe("Unable to save the budget")
  })
})

describe("useProviderLimits limit history", () => {
  it("does not fetch when closed or when limits have no active auth rail", () => {
    const historySpy = vi.spyOn(apiService, "getLimitHistory")

    const closed = renderController({ historyOpen: false })
    expect(closed.result.current.history).toEqual([])
    expect(closed.result.current.historyLoading).toBe(false)
    expect(closed.result.current.historyError).toBeNull()
    expect(closed.result.current.hasMoreHistory).toBe(false)
    expect(historySpy).not.toHaveBeenCalled()

    const noAuth = renderController({ historyOpen: true, limits: makeLimits({ auths: [] }) })
    expect(noAuth.result.current.history).toEqual([])
    expect(noAuth.result.current.historyLoading).toBe(false)
    expect(noAuth.result.current.historyError).toBeNull()
    expect(noAuth.result.current.hasMoreHistory).toBe(false)
    expect(historySpy).not.toHaveBeenCalled()
  })

  it("loads the initial page while open, supports empty history, and maps provider id", async () => {
    const req = deferred<unknown>()
    const historySpy = vi.spyOn(apiService, "getLimitHistory").mockReturnValueOnce(req.promise)

    const { result } = renderController({ providerId: "youcom", historyOpen: true })
    expect(result.current.historyLoading).toBe(true)
    expect(result.current.history).toEqual([])
    expect(result.current.hasMoreHistory).toBe(false)
    expect(historySpy).toHaveBeenCalledWith({ backendId: "you", authMode: "keyed" })

    await act(async () => {
      req.resolve({ events: [], next_cursor: null })
      await req.promise
    })
    expect(result.current.historyLoading).toBe(false)
    expect(result.current.history).toEqual([])
    expect(result.current.historyError).toBeNull()
    expect(result.current.hasMoreHistory).toBe(false)
  })

  it("surfaces initial load errors with fallback copy for non-Error failures", async () => {
    const historySpy = vi
      .spyOn(apiService, "getLimitHistory")
      .mockRejectedValueOnce(new Error("history offline"))
      .mockRejectedValueOnce(null)

    const { result, rerender, refreshDashboard } = renderController({ historyOpen: true })
    await waitFor(() => expect(result.current.historyLoading).toBe(false))
    expect(result.current.historyError).toBe("history offline")
    expect(result.current.history).toEqual([])

    rerender({
      providerId: "sample",
      limits: makeLimits({ version: 2 }),
      refreshDashboard,
      historyOpen: true,
    })
    expect(result.current.historyLoading).toBe(true)
    await waitFor(() => expect(result.current.historyLoading).toBe(false))
    expect(result.current.historyError).toBe("Unable to load limit history")
    expect(historySpy).toHaveBeenCalledTimes(2)
  })

  it("discards stale initial responses and errors when closed or snapshot changes", async () => {
    const first = deferred<unknown>()
    const second = deferred<unknown>()
    const third = deferred<unknown>()
    vi.spyOn(apiService, "getLimitHistory")
      .mockReturnValueOnce(first.promise)
      .mockReturnValueOnce(second.promise)
      .mockReturnValueOnce(third.promise)

    const { result, rerender, refreshDashboard } = renderController({ historyOpen: true })
    expect(result.current.historyLoading).toBe(true)

    // Switch snapshot while first request is still pending.
    rerender({
      providerId: "sample",
      limits: makeLimits({ version: 2 }),
      refreshDashboard,
      historyOpen: true,
    })
    expect(result.current.historyLoading).toBe(true)

    await act(async () => {
      first.resolve({ events: [historyEvent("stale-1")], next_cursor: "stale-cursor" })
      await first.promise
    })
    // Stale first response must not clear loading or populate events for version 2.
    expect(result.current.historyLoading).toBe(true)
    expect(result.current.history).toEqual([])

    // Close modal while second request is pending, then reject second request.
    rerender({
      providerId: "sample",
      limits: makeLimits({ version: 2 }),
      refreshDashboard,
      historyOpen: false,
    })
    expect(result.current.historyLoading).toBe(false)
    await act(async () => {
      second.reject(new Error("stale failure"))
      await second.promise.catch(() => {})
    })
    expect(result.current.historyError).toBeNull()

    // Reopen on a newer generated_at timestamp with the same version and verify fresh response lands cleanly.
    rerender({
      providerId: "sample",
      limits: makeLimits({ version: 2, generated_at: "2026-11-08T10:05:00Z" }),
      refreshDashboard,
      historyOpen: true,
    })
    await act(async () => {
      third.resolve({ events: [historyEvent("fresh-3")], next_cursor: null })
      await third.promise
    })
    expect(result.current.historyLoading).toBe(false)
    expect(result.current.history.map((e) => e.event_id)).toEqual(["fresh-3"])
  })

  it("paginates older events, prevents duplicate loads while busy, and handles load-more errors", async () => {
    const page1 = deferred<unknown>()
    const page2 = deferred<unknown>()
    const page3Fail = deferred<unknown>()
    const page3Ok = deferred<unknown>()
    const historySpy = vi
      .spyOn(apiService, "getLimitHistory")
      .mockReturnValueOnce(page1.promise)
      .mockReturnValueOnce(page2.promise)
      .mockReturnValueOnce(page3Fail.promise)
      .mockReturnValueOnce(page3Ok.promise)

    const { result } = renderController({ historyOpen: true })
    // loadMore while initial load is in flight is ignored.
    await act(() => result.current.loadMoreHistory())
    expect(historySpy).toHaveBeenCalledTimes(1)

    await act(async () => {
      page1.resolve({ events: [historyEvent("evt-1")], next_cursor: "cursor-2" })
      await page1.promise
    })
    expect(result.current.history.map((e) => e.event_id)).toEqual(["evt-1"])
    expect(result.current.hasMoreHistory).toBe(true)
    expect(result.current.historyLoading).toBe(false)

    // Start loading page 2; duplicate loadMore while in flight must be ignored.
    let load2!: Promise<void>
    act(() => {
      load2 = result.current.loadMoreHistory()
    })
    expect(result.current.historyLoading).toBe(true)
    await act(() => result.current.loadMoreHistory())
    expect(historySpy).toHaveBeenCalledTimes(2)
    expect(historySpy).toHaveBeenNthCalledWith(2, {
      backendId: "sample",
      authMode: "keyed",
      cursor: "cursor-2",
    })

    await act(async () => {
      page2.resolve({ events: [historyEvent("evt-2")], next_cursor: "cursor-3" })
      await load2
    })
    expect(result.current.historyLoading).toBe(false)
    expect(result.current.historyError).toBeNull()
    expect(result.current.hasMoreHistory).toBe(true)
    expect(result.current.history.map((e) => e.event_id)).toEqual(["evt-1", "evt-2"])

    // Page 3 fails with a non-Error: keeps prior events, clears loading, shows fallback error.
    let load3Fail!: Promise<void>
    act(() => {
      load3Fail = result.current.loadMoreHistory()
    })
    await act(async () => {
      page3Fail.reject(null)
      await load3Fail
    })
    expect(result.current.historyLoading).toBe(false)
    expect(result.current.historyError).toBe("Unable to load limit history")
    expect(result.current.history.map((e) => e.event_id)).toEqual(["evt-1", "evt-2"])
    expect(result.current.hasMoreHistory).toBe(true)

    // Retry page 3 succeeds: appends evt-3, clears error and cursor.
    let load3Ok!: Promise<void>
    act(() => {
      load3Ok = result.current.loadMoreHistory()
    })
    await act(async () => {
      page3Ok.resolve({ events: [historyEvent("evt-3")], next_cursor: null })
      await load3Ok
    })
    expect(result.current.historyLoading).toBe(false)
    expect(result.current.historyError).toBeNull()
    expect(result.current.hasMoreHistory).toBe(false)
    expect(result.current.history.map((e) => e.event_id)).toEqual(["evt-1", "evt-2", "evt-3"])

    // loadMore with null cursor is a no-op.
    await act(() => result.current.loadMoreHistory())
    expect(historySpy).toHaveBeenCalledTimes(4)
  })

  it("ignores stale loadMoreHistory resolutions and rejections after the rail key changes", async () => {
    const loadMoreSuccess = deferred<unknown>()
    const nextKeyPage = deferred<unknown>()
    const loadMoreFailure = deferred<unknown>()
    const finalKeyPage = deferred<unknown>()
    vi.spyOn(apiService, "getLimitHistory")
      .mockResolvedValueOnce({ events: [historyEvent("v1-a")], next_cursor: "c1" })
      .mockReturnValueOnce(loadMoreSuccess.promise)
      .mockReturnValueOnce(nextKeyPage.promise)
      .mockReturnValueOnce(loadMoreFailure.promise)
      .mockReturnValueOnce(finalKeyPage.promise)

    const { result, rerender, refreshDashboard } = renderController({ historyOpen: true })
    await waitFor(() => expect(result.current.historyLoading).toBe(false))

    let staleSuccess!: Promise<void>
    act(() => {
      staleSuccess = result.current.loadMoreHistory()
    })

    // Switch snapshot while loadMoreSuccess is in flight.
    rerender({
      providerId: "sample",
      limits: makeLimits({ version: 2 }),
      refreshDashboard,
      historyOpen: true,
    })
    await act(async () => {
      nextKeyPage.resolve({ events: [historyEvent("v2-a")], next_cursor: "c2" })
      await nextKeyPage.promise
    })
    await act(async () => {
      loadMoreSuccess.resolve({ events: [historyEvent("v1-b")], next_cursor: null })
      await staleSuccess
    })
    expect(result.current.history.map((e) => e.event_id)).toEqual(["v2-a"])
    expect(result.current.hasMoreHistory).toBe(true)

    // Now start a second loadMore on v2 and switch to v3 before it rejects.
    let staleFail!: Promise<void>
    act(() => {
      staleFail = result.current.loadMoreHistory()
    })
    rerender({
      providerId: "sample",
      limits: makeLimits({ active_auth_mode: "keyless", auths: [authEntry("keyless")], version: 2 }),
      refreshDashboard,
      historyOpen: true,
    })
    await act(async () => {
      finalKeyPage.resolve({ events: [historyEvent("keyless-a")], next_cursor: null })
      await finalKeyPage.promise
    })
    await act(async () => {
      loadMoreFailure.reject(new Error("stale load-more failure"))
      await staleFail
    })
    expect(result.current.history.map((e) => e.event_id)).toEqual(["keyless-a"])
    expect(result.current.historyError).toBeNull()
  })
})
