import React from "react"
import { afterEach, describe, expect, it, vi } from "vitest"
import { act, renderHook, waitFor } from "@testing-library/react"
import { deferred, err, installFetchStub, ok } from "@/test/fetchMock"
import { dashboardFixture } from "@/test/backendFixtures"
import { DashboardProvider } from "./DashboardContext"
import { useDashboard } from "./useDashboard"

function makeWrapper(canReadControls = true) {
  return ({ children }: { children: React.ReactNode }) => (
    <DashboardProvider
      showToast={vi.fn()}
      catalogNameOf={(id) => id}
      canReadControls={canReadControls}
      canEditControls={canReadControls}
    >
      {children}
    </DashboardProvider>
  )
}

describe("DashboardContext", () => {
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it("does not fetch on mount until a consumer requests dashboard data", () => {
    const stub = installFetchStub((req) =>
      req.url.startsWith("/dashboard") ? ok(dashboardFixture()) : err(404, null)
    )
    const { result } = renderHook(() => useDashboard(), { wrapper: makeWrapper(true) })

    expect(stub.requests).toHaveLength(0)
    expect(result.current.usageLoading).toBe(false)
  })

  it("deduplicates concurrent ensureDashboardLoaded calls and skips refetch once loaded", async () => {
    const gate = deferred<Response>()
    const stub = installFetchStub((req) =>
      req.url.startsWith("/dashboard") ? gate.promise : err(404, null)
    )
    const { result } = renderHook(() => useDashboard(), { wrapper: makeWrapper(true) })

    let p1!: Promise<void>
    let p2!: Promise<void>
    act(() => {
      p1 = result.current.ensureDashboardLoaded()
      p2 = result.current.ensureDashboardLoaded()
    })

    expect(stub.requests).toHaveLength(1)
    await act(async () => {
      gate.resolve(ok(dashboardFixture()))
      await Promise.all([p1, p2])
    })

    await waitFor(() => expect(result.current.usageLoading).toBe(false))
    expect(result.current.usageEvents).toHaveLength(2)

    // Subsequent ensureDashboardLoaded across routes does not trigger another fetch.
    await act(async () => {
      await result.current.ensureDashboardLoaded()
    })
    expect(stub.requests).toHaveLength(1)

    // Explicit refreshDashboard still performs a fresh network fetch.
    await act(async () => {
      await result.current.refreshDashboard()
    })
    expect(stub.requests).toHaveLength(2)
  })

  it("retries on ensureDashboardLoaded after a prior load error", async () => {
    let calls = 0
    const stub = installFetchStub((req) => {
      if (!req.url.startsWith("/dashboard")) return err(404, null)
      calls += 1
      return calls === 1 ? err(503, { detail: "down" }) : ok(dashboardFixture())
    })
    const { result } = renderHook(() => useDashboard(), { wrapper: makeWrapper(true) })

    await act(async () => {
      await result.current.ensureDashboardLoaded()
    })
    expect(result.current.usageError).toContain("down")

    await act(async () => {
      await result.current.ensureDashboardLoaded()
    })
    expect(stub.requests).toHaveLength(2)
    expect(result.current.usageError).toBeNull()
    expect(result.current.usageEvents).toHaveLength(2)
  })

  it("preserves previously loaded dashboard state when a subsequent refresh fails", async () => {
    let calls = 0
    installFetchStub((req) => {
      if (!req.url.startsWith("/dashboard")) return err(404, null)
      calls += 1
      return calls === 1 ? ok(dashboardFixture()) : err(503, { detail: "dashboard down" })
    })
    const { result } = renderHook(() => useDashboard(), { wrapper: makeWrapper(true) })

    await act(async () => {
      await result.current.ensureDashboardLoaded()
    })
    expect(result.current.usageEvents).toHaveLength(2)
    expect(result.current.usageError).toBeNull()

    await act(async () => {
      await result.current.refreshDashboard()
    })
    expect(result.current.usageError).toContain("dashboard down")
    expect(result.current.usageEvents).toHaveLength(2)
    expect(result.current.usageTotals).not.toHaveLength(0)
  })

  it("never fetches when canReadControls is false", async () => {
    const stub = installFetchStub(() => ok(dashboardFixture()))
    const { result } = renderHook(() => useDashboard(), { wrapper: makeWrapper(false) })

    await act(async () => {
      await result.current.ensureDashboardLoaded()
    })
    expect(stub.requests).toHaveLength(0)
    expect(result.current.usageLoading).toBe(false)
  })
})
