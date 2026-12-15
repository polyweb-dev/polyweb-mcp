import { describe, expect, it, vi } from "vitest"
import { act, renderHook } from "@testing-library/react"
import type { ReactNode } from "react"
import type { ProjectPool } from "@/domains/projects"
import { NotificationsContext } from "@/shared/notifications/context"
import { usePoolOperation } from "./usePoolOperation"

const vault = vi.hoisted(() => ({ updateKeyPool: vi.fn() }))
vi.mock("@/domains/vault", () => vault)

const pool = (id: string) => ({ pool_id: id, provider_type: "tavily", operations: ["search", "fetch"] }) as unknown as ProjectPool

describe("usePoolOperation", () => {
  it("leaves a live Undo open when a toggle is dropped behind another write", async () => {
    const showToast = vi.fn(() => "toast-1")
    const dismissToast = vi.fn()
    const wrapper = ({ children }: { children: ReactNode }) => (
      <NotificationsContext.Provider value={{ toasts: [], showToast, dismissToast }}>{children}</NotificationsContext.Provider>
    )
    const { result } = renderHook(() => usePoolOperation(vi.fn()), { wrapper })
    vault.updateKeyPool.mockResolvedValueOnce({})
    await act(async () => { result.current.toggle(pool("pool-1"), "search", false) })
    expect(showToast).toHaveBeenCalledTimes(1)

    let finish = () => {}
    vault.updateKeyPool.mockReturnValueOnce(new Promise<void>((resolve) => { finish = resolve }))
    act(() => result.current.toggle(pool("pool-2"), "search", false))
    act(() => result.current.toggle(pool("pool-1"), "fetch", false))
    expect(dismissToast).not.toHaveBeenCalled()
    await act(async () => { finish() })

    act(() => result.current.closeUndo("pool-1"))
    expect(dismissToast).toHaveBeenCalledWith("toast-1")
  })
})
