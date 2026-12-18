import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { act, renderHook } from "@testing-library/react"
import { useSettledRevision } from "./useSettledRevision"

beforeEach(() => { vi.useFakeTimers() })
afterEach(() => { vi.useRealTimers() })

describe("useSettledRevision", () => {
  it("starts settled, reports pending while a change settles, and bumps once per settled change", () => {
    const { result, rerender } = renderHook(({ value }) => useSettledRevision(value, 300), { initialProps: { value: "" } })
    expect(result.current).toEqual({ revision: 0, pending: false })

    rerender({ value: "s" })
    rerender({ value: "sk" })
    expect(result.current).toEqual({ revision: 0, pending: true })
    act(() => { vi.advanceTimersByTime(299) })
    expect(result.current.revision).toBe(0)
    act(() => { vi.advanceTimersByTime(1) })
    expect(result.current).toEqual({ revision: 1, pending: false })

    // Returning to the settled value before the delay elapses is no change at all.
    rerender({ value: "skx" })
    rerender({ value: "sk" })
    act(() => { vi.advanceTimersByTime(300) })
    expect(result.current).toEqual({ revision: 1, pending: false })
    expect(JSON.stringify(result.current)).not.toContain("sk")
  })
})
