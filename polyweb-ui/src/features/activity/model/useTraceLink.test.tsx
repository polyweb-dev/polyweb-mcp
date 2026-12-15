import { afterEach, describe, expect, it, vi } from "vitest"
import { renderHook, waitFor } from "@testing-library/react"
import { StrictMode } from "react"
import type { ReactNode } from "react"
import { MemoryRouter } from "react-router"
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

  it("builds the Activity address of one trace", () => {
    expect(traceLink("https://pw.example", "p 1", "t/2")).toBe("https://pw.example/p/p%201/activity?trace=t%2F2")
  })
})
