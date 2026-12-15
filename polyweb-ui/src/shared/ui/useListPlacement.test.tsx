import { renderHook } from "@testing-library/react"
import { afterEach, describe, expect, it, vi } from "vitest"
import { useListPlacement } from "./useListPlacement"

function rect(left: number, top: number, width: number, height: number): DOMRect {
  return { left, top, width, height, right: left + width, bottom: top + height, x: left, y: top, toJSON: () => ({}) } as DOMRect
}

describe("useListPlacement", () => {
  afterEach(() => {
    document.body.innerHTML = ""
    vi.restoreAllMocks()
  })

  it("keeps a list opened near the right edge inside the viewport", () => {
    vi.spyOn(window, "innerWidth", "get").mockReturnValue(1440)
    vi.spyOn(window, "innerHeight", "get").mockReturnValue(900)
    const host = document.createElement("div")
    host.dataset.slot = "dialog-content"
    const trigger = document.createElement("button")
    host.appendChild(trigger)
    document.body.appendChild(host)
    host.getBoundingClientRect = () => rect(960, 0, 480, 900)
    trigger.getBoundingClientRect = () => rect(1200, 200, 200, 32)

    const triggerRef = { current: trigger }
    const { result } = renderHook(() => useListPlacement(true, triggerRef))

    // 1440 - 1200 - 16: the list may widen past its trigger but not past the viewport.
    expect(result.current?.style.maxWidth).toBe(224)
    expect(result.current?.style.minWidth).toBe(200)
  })
})
