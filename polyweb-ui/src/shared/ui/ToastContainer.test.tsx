import { describe, expect, it, vi } from "vitest"
import { fireEvent, render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { ToastContainer } from "./ToastContainer"

describe("ToastContainer", () => {
  it("announces status toasts politely and error toasts assertively", async () => {
    const user = userEvent.setup()
    const onDismiss = vi.fn()

    render(
      <ToastContainer
        toasts={[
          { id: "t1", message: "Pool saved", type: "success" },
          { id: "t2", message: "Provider sync failed", type: "error" },
          { id: "t3", message: "Quota nearing limit", type: "warning" },
        ]}
        onDismiss={onDismiss}
      />
    )

    const statuses = screen.getAllByRole("status")
    expect(statuses).toHaveLength(2)
    expect(statuses[0]).toHaveTextContent("Pool saved")
    expect(statuses[0]).toHaveAttribute("aria-live", "polite")
    expect(statuses[0]).toHaveAttribute("aria-atomic", "true")
    expect(statuses[1]).toHaveTextContent("Quota nearing limit")
    expect(statuses[1]).toHaveAttribute("aria-live", "polite")

    const alert = screen.getByRole("alert")
    expect(alert).toHaveTextContent("Provider sync failed")
    expect(alert).toHaveAttribute("aria-live", "assertive")
    expect(alert).toHaveAttribute("aria-atomic", "true")

    const dismissButtons = screen.getAllByRole("button", { name: "Dismiss" })
    expect(dismissButtons[0]).toHaveAttribute("type", "button")
    await user.click(dismissButtons[0]!)
    expect(onDismiss).toHaveBeenCalledWith("t1")
  })

  it("runs a toast's action and then dismisses it", () => {
    const onAction = vi.fn()
    const onDismiss = vi.fn()
    render(<ToastContainer toasts={[{ id: "t1", message: "Removed", type: "success", action: { label: "Undo", onAction } }]} onDismiss={onDismiss} />)
    fireEvent.click(screen.getByRole("button", { name: "Undo" }))
    expect(onAction).toHaveBeenCalledOnce()
    expect(onDismiss).toHaveBeenCalledWith("t1")
  })
})
