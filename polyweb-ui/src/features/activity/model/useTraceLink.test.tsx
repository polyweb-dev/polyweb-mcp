import { describe, expect, it, vi } from "vitest"
import { renderHook } from "@testing-library/react"
import type { ReactNode } from "react"
import { MemoryRouter } from "react-router"
import { traceLink, useTraceLink } from "./useTraceLink"

describe("useTraceLink", () => {
  it("opens the trace named in the URL once", () => {
    const openTrace = vi.fn()
    const wrapper = ({ children }: { children: ReactNode }) => <MemoryRouter initialEntries={["/p/p1/activity?trace=t-9"]}>{children}</MemoryRouter>
    const { rerender } = renderHook(() => useTraceLink({ selection: null, openTrace, closeTrace: vi.fn() }), { wrapper })
    rerender()
    expect(openTrace).toHaveBeenCalledTimes(1)
    expect(openTrace).toHaveBeenCalledWith("t-9")
  })

  it("builds the Activity address of one trace", () => {
    expect(traceLink("https://pw.example", "p 1", "t/2")).toBe("https://pw.example/p/p%201/activity?trace=t%2F2")
  })
})
