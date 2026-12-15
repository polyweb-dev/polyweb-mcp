import { act, renderHook } from "@testing-library/react"
import type { ReactNode } from "react"
import { afterEach, describe, expect, it, vi } from "vitest"
import { NotificationsProvider } from "./NotificationsContext"
import { useNotifications } from "./useNotifications"

const wrapper = ({ children }: { children: ReactNode }) => <NotificationsProvider>{children}</NotificationsProvider>

describe("NotificationsProvider", () => {
  afterEach(() => {
    vi.useRealTimers()
  })

  it("clears a toast's dismiss timer when it closes early, and every timer on unmount", () => {
    vi.useFakeTimers()
    const { result, unmount } = renderHook(() => useNotifications(), { wrapper })
    let first = ""
    act(() => {
      first = String(result.current.showToast("Saved", "success"))
      result.current.showToast("Removed", "success", { action: { label: "Undo", onAction: () => {} } })
    })
    expect(vi.getTimerCount()).toBe(2)
    act(() => result.current.dismissToast(first))
    expect(vi.getTimerCount()).toBe(1)
    unmount()
    expect(vi.getTimerCount()).toBe(0)
  })
})
