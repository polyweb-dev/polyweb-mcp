import { describe, expect, it } from "vitest"
import { render, screen } from "@testing-library/react"
import { ToastContainer } from "./ToastContainer"

describe("toast surface (#272 §3.2)", () => {
  it("sits on the raised surface with a shadow, so it is not read as part of the dialog behind it", () => {
    render(<ToastContainer toasts={[{ id: "t", message: "Removed", type: "success" }]} onDismiss={() => {}} />)
    const toast = screen.getByRole("status")
    expect(toast.style.background).toBe("var(--raised)")
    // jsdom drops the `border` shorthand when its value is a custom property,
    // so only the left accent is readable here; the border is checked visually.
    expect(toast.style.borderLeft).toContain("3px solid")
    expect(toast.className).toContain("shadow-lg")
  })

  it("uses the AA ink for the action link", () => {
    render(<ToastContainer toasts={[{ id: "t", message: "Removed", type: "success", action: { label: "Undo", onAction: () => {} } }]} onDismiss={() => {}} />)
    expect(screen.getByRole("button", { name: "Undo" }).className).toContain("text-[var(--signal-ink)]")
  })
})
