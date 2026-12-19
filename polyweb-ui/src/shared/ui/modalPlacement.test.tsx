import { describe, expect, it } from "vitest"
import { render, screen } from "@testing-library/react"
import { ConfirmDialog } from "./ConfirmDialog"
import { Modal } from "./Modal"

function popupOf(name: string) {
  return screen.getByRole("dialog", { name }).closest("[data-placement]")
}

/**
 * Every dialog in the application opens centred. A page cannot opt a group of
 * dialogs into another placement: setup, edit and confirmation dialogs all
 * look the same wherever they are opened from.
 */
describe("Modal placement", () => {
  it("opens a dialog centred", () => {
    render(<Modal isOpen onClose={() => {}} title="Add key"><p>Body</p></Modal>)
    expect(popupOf("Add key")).toHaveAttribute("data-placement", "center")
  })

  it("opens a confirmation centred", () => {
    render(<ConfirmDialog open title="Delete key?" message="This cannot be undone" confirmLabel="Delete"
      pending={false} onConfirm={() => {}} onClose={() => {}} />)
    expect(popupOf("Delete key?")).toHaveAttribute("data-placement", "center")
  })

  it("gives the popup the centred card shape, not a docked panel", () => {
    render(<Modal isOpen onClose={() => {}} title="Set up Exa"><p>Body</p></Modal>)
    const popup = popupOf("Set up Exa") as HTMLElement | null
    expect(popup).not.toBeNull()
    const className = popup?.className ?? ""
    expect(className).toMatch(/\btop-1\/2\b/)
    expect(className).toMatch(/\bleft-1\/2\b/)
    expect(className).not.toMatch(/slide-in-from-right|slide-out-to-right/)
    expect(className).not.toMatch(/\brounded-none\b/)
  })
})
