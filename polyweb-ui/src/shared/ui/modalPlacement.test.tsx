import { describe, expect, it } from "vitest"
import { render, screen } from "@testing-library/react"
import { ConfirmDialog } from "./ConfirmDialog"
import { Modal } from "./Modal"
import { ModalPlacementContext } from "./modalPlacement"

function popupOf(name: string) {
  return screen.getByRole("dialog", { name }).closest("[data-placement]")
}

describe("Modal placement", () => {
  it("opens centred by default", () => {
    render(<Modal isOpen onClose={() => {}} title="Add key"><p>Body</p></Modal>)
    expect(popupOf("Add key")).toHaveAttribute("data-placement", "center")
  })

  it("opens as a side panel inside a side placement", () => {
    render(<ModalPlacementContext.Provider value="side">
      <Modal isOpen onClose={() => {}} title="Set up Exa"><p>Body</p></Modal>
    </ModalPlacementContext.Provider>)
    expect(popupOf("Set up Exa")).toHaveAttribute("data-placement", "side")
  })

  it("keeps a confirmation centred even over a side panel", () => {
    render(<ModalPlacementContext.Provider value="side">
      <ConfirmDialog open title="Delete key?" message="This cannot be undone" confirmLabel="Delete"
        pending={false} onConfirm={() => {}} onClose={() => {}} />
    </ModalPlacementContext.Provider>)
    expect(popupOf("Delete key?")).toHaveAttribute("data-placement", "center")
  })

  it("does not override side-panel border-y-0 border-r-0 with an inline border style", () => {
    render(<ModalPlacementContext.Provider value="side">
      <Modal isOpen onClose={() => {}} title="Set up Exa"><p>Body</p></Modal>
    </ModalPlacementContext.Provider>)
    const popup = popupOf("Set up Exa") as HTMLElement | null
    expect(popup).not.toBeNull()
    expect(popup?.style.border ?? "").toBe("")
  })

  it("disables side-panel slide animation under prefers-reduced-motion", () => {
    render(<ModalPlacementContext.Provider value="side">
      <Modal isOpen onClose={() => {}} title="Set up Exa"><p>Body</p></Modal>
    </ModalPlacementContext.Provider>)
    const popup = popupOf("Set up Exa")
    expect(popup?.className ?? "").toMatch(/\bmotion-reduce:(animate-none|duration-0)\b/)
  })
})
