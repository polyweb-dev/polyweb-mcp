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

  it("runs onDismiss once when a toast closes without its action, by timer or by Dismiss", () => {
    vi.useFakeTimers()
    const { result } = renderHook(() => useNotifications(), { wrapper })
    const timedOut = vi.fn()
    const dismissed = vi.fn()
    let second = ""
    act(() => {
      result.current.showToast("Removed", "success", { action: { label: "Undo", onAction: () => {} }, onDismiss: timedOut })
      second = String(result.current.showToast("Removed", "success", { action: { label: "Undo", onAction: () => {} }, onDismiss: dismissed }))
    })
    act(() => result.current.dismissToast(second))
    act(() => result.current.dismissToast(second))
    expect(dismissed).toHaveBeenCalledTimes(1)
    act(() => vi.runAllTimers())
    expect(timedOut).toHaveBeenCalledTimes(1)
  })

  it("does not run onDismiss when the toast's action was pressed", () => {
    const { result } = renderHook(() => useNotifications(), { wrapper })
    const onDismiss = vi.fn()
    const onAction = vi.fn()
    let id = ""
    act(() => {
      id = String(result.current.showToast("Removed", "success", { action: { label: "Undo", onAction }, onDismiss }))
    })
    // The toast stack presses the action, then closes the toast.
    act(() => {
      result.current.toasts.find((toast) => toast.id === id)?.action?.onAction()
      result.current.dismissToast(id)
    })
    expect(onAction).toHaveBeenCalledTimes(1)
    expect(onDismiss).not.toHaveBeenCalled()
  })
})
