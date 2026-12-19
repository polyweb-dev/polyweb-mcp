import { afterEach, describe, expect, it, vi } from "vitest"
import { act, renderHook, waitFor } from "@testing-library/react"
import { StrictMode } from "react"
import type { ReactNode } from "react"
import { MemoryRouter, useLocation, useNavigate } from "react-router"
import { installFetchStub, ok } from "@/test/fetchMock"
import { SUCCESS_TRACE_ID, traceDetailFixture, traceListFixture } from "@/test/fixtures/activity"
import { PROJECT_ALPHA_ID } from "@/test/accessFixtures"
import { selectedTraceState, useActivityController } from "./useActivityController"
import { traceLink, useTraceLink } from "./useTraceLink"

let restore: (() => void) | null = null
afterEach(() => { restore?.(); restore = null })

describe("useTraceLink", () => {
  it("opens the trace named in the URL once", () => {
    const openTrace = vi.fn()
    const wrapper = ({ children }: { children: ReactNode }) => <MemoryRouter initialEntries={["/p/p1/activity?trace=t-9"]}>{children}</MemoryRouter>
    const { rerender } = renderHook(() => useTraceLink({ selection: null, openTrace, closeTrace: vi.fn() }), { wrapper })
    rerender()
    expect(openTrace).toHaveBeenCalledTimes(1)
    expect(openTrace).toHaveBeenCalledWith("t-9")
  })

  it("loads the linked trace under StrictMode, whose remount aborts the first request", async () => {
    const stub = installFetchStub((req) => {
      if (req.url.includes(`/traces/${SUCCESS_TRACE_ID}`)) return ok(traceDetailFixture())
      return ok(traceListFixture())
    })
    restore = () => { vi.unstubAllGlobals(); void stub }
    const wrapper = ({ children }: { children: ReactNode }) => (
      <StrictMode>
        <MemoryRouter initialEntries={[`/p/${PROJECT_ALPHA_ID}/activity?trace=${SUCCESS_TRACE_ID}`]}>{children}</MemoryRouter>
      </StrictMode>
    )
    const { result } = renderHook(() => {
      const controller = useActivityController(PROJECT_ALPHA_ID, { operation: null, outcome: null, provider: null })
      useTraceLink(controller)
      return selectedTraceState(controller)
    }, { wrapper })
    await waitFor(() => expect(result.current.status).toBe("ready"))
  })

  it.each(["?trace=", "?trace=%20"])("ignores an empty link (%s)", (search) => {
    const openTrace = vi.fn()
    const wrapper = ({ children }: { children: ReactNode }) => <MemoryRouter initialEntries={[`/p/p1/activity${search}`]}>{children}</MemoryRouter>
    renderHook(() => useTraceLink({ selection: null, openTrace, closeTrace: vi.fn() }), { wrapper })
    expect(openTrace).not.toHaveBeenCalled()
  })

  it("writes the trace on open and clears it on close without reopening", () => {
    const openTrace = vi.fn()
    const closeTrace = vi.fn()
    const wrapper = ({ children }: { children: ReactNode }) => <MemoryRouter initialEntries={["/p/p1/activity?outcome=error"]}>{children}</MemoryRouter>
    const { result, rerender } = renderHook(({ selection }: { selection: { traceId: string } | null }) => ({
      link: useTraceLink({ selection, openTrace, closeTrace }), search: useLocation().search,
    }), { wrapper, initialProps: { selection: null as { traceId: string } | null } })
    act(() => result.current.link.open("t-1", "span-2"))
    rerender({ selection: { traceId: "t-1" } })
    expect(openTrace).toHaveBeenCalledWith("t-1", "span-2")
    expect(result.current.search).toBe("?outcome=error&trace=t-1")
    act(() => result.current.link.close())
    rerender({ selection: null })
    expect(closeTrace).toHaveBeenCalledTimes(1)
    expect(result.current.search).toBe("?outcome=error")
    expect(openTrace).toHaveBeenCalledTimes(1)
  })

  it("closes the trace when the link leaves the URL", () => {
    const closeTrace = vi.fn()
    const wrapper = ({ children }: { children: ReactNode }) => <MemoryRouter initialEntries={["/p/p1/activity?trace=t-9"]}>{children}</MemoryRouter>
    const { result } = renderHook(() => {
      useTraceLink({ selection: { traceId: "t-9" }, openTrace: vi.fn(), closeTrace })
      return useNavigate()
    }, { wrapper })
    act(() => { void result.current("/p/p1/activity") })
    expect(closeTrace).toHaveBeenCalledTimes(1)
  })

  it("builds the Activity address of one trace", () => {
    expect(traceLink("https://pw.example", "p 1", "t/2")).toBe("https://pw.example/p/p%201/activity?trace=t%2F2")
  })

  it("repro #246: browser Back closes an opened trace and stays on Activity instead of leaving the page", () => {
    const openTrace = vi.fn()
    const closeTrace = vi.fn()
    const wrapper = ({ children }: { children: ReactNode }) => (
      <MemoryRouter initialEntries={["/p/p1/providers", "/p/p1/activity"]} initialIndex={1}>
        {children}
      </MemoryRouter>
    )
    const { result, rerender } = renderHook(({ selection }: { selection: { traceId: string } | null }) => ({
      link: useTraceLink({ selection, openTrace, closeTrace }),
      location: useLocation(),
      navigate: useNavigate(),
    }), { wrapper, initialProps: { selection: null as { traceId: string } | null } })

    act(() => result.current.link.open("t-1"))
    rerender({ selection: { traceId: "t-1" } })
    expect(result.current.location.pathname).toBe("/p/p1/activity")
    expect(result.current.location.search).toBe("?trace=t-1")

    act(() => { void result.current.navigate(-1) })
    expect(result.current.location.pathname).toBe("/p/p1/activity")
    expect(result.current.location.search).toBe("")
    expect(closeTrace).toHaveBeenCalledTimes(1)
  })

  it("closing an opened trace goes back over its entry, so Back then leaves Activity instead of reopening it", () => {
    const openTrace = vi.fn()
    const closeTrace = vi.fn()
    const wrapper = ({ children }: { children: ReactNode }) => (
      <MemoryRouter initialEntries={["/p/p1/providers", "/p/p1/activity"]} initialIndex={1}>
        {children}
      </MemoryRouter>
    )
    const { result, rerender } = renderHook(({ selection }: { selection: { traceId: string } | null }) => ({
      link: useTraceLink({ selection, openTrace, closeTrace }),
      location: useLocation(),
      navigate: useNavigate(),
    }), { wrapper, initialProps: { selection: null as { traceId: string } | null } })

    act(() => result.current.link.open("t-1"))
    rerender({ selection: { traceId: "t-1" } })
    act(() => result.current.link.close())
    rerender({ selection: null })
    expect(result.current.location.pathname).toBe("/p/p1/activity")
    expect(result.current.location.search).toBe("")
    expect(openTrace).toHaveBeenCalledTimes(1)

    act(() => { void result.current.navigate(-1) })
    expect(result.current.location.pathname).toBe("/p/p1/providers")
  })
})
