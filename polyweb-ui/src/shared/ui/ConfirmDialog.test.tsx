import { afterEach, describe, expect, it, vi } from "vitest"
import { render, screen, waitFor, within } from "@testing-library/react"
import { ConfirmDialog } from "./ConfirmDialog"

describe("ConfirmDialog", () => {
  const originalGetAnimations = Element.prototype.getAnimations

  afterEach(() => {
    if (originalGetAnimations === undefined) {
      Reflect.deleteProperty(Element.prototype, "getAnimations")
    } else {
      Element.prototype.getAnimations = originalGetAnimations
    }
  })

  it("retains prior title, message, and confirm label during close fade and never renders an empty button", async () => {
    let finishExit = () => {}
    const exitFinished = new Promise<void>((resolve) => {
      finishExit = resolve
    })
    Element.prototype.getAnimations = () => [{ finished: exitFinished } as unknown as Animation]

    const view = render(
      <ConfirmDialog
        open
        title="Delete cached entry?"
        message="Remove this entry from the cache"
        confirmLabel="Delete entry"
        pending={false}
        onConfirm={() => {}}
        onClose={() => {}}
      />
    )
    const openDialog = screen.getByRole("dialog", { name: "Delete cached entry?" })
    expect(within(openDialog).getByRole("button", { name: "Delete entry" })).toBeInTheDocument()

    view.rerender(
      <ConfirmDialog
        open={false}
        title=""
        message={null}
        confirmLabel=""
        pending={false}
        onConfirm={() => {}}
        onClose={() => {}}
      />
    )
    const closingDialog = screen.getByRole("dialog", { name: "Delete cached entry?" })
    expect(within(closingDialog).getByText("Remove this entry from the cache")).toBeInTheDocument()
    expect(within(closingDialog).getByRole("button", { name: "Delete entry" })).toBeInTheDocument()
    for (const btn of within(closingDialog).getAllByRole("button")) {
      expect(btn).toHaveAccessibleName()
    }

    finishExit()
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull())

    view.rerender(
      <ConfirmDialog
        open
        title="Confirm action"
        message="Proceed with default label"
        confirmLabel=""
        tone="default"
        pending={false}
        onConfirm={() => {}}
        onClose={() => {}}
      />
    )
    expect(within(screen.getByRole("dialog", { name: "Confirm action" })).getByRole("button", { name: "Confirm" })).toBeInTheDocument()
  })

  it("calls its handlers with no arguments, never the click event", async () => {
    const onConfirm = vi.fn()
    const onClose = vi.fn()
    render(<ConfirmDialog open title="Remove?" message="Remove it" confirmLabel="Remove" pending={false} onConfirm={onConfirm} onClose={onClose} />)
    screen.getByRole("button", { name: "Remove" }).click()
    screen.getByRole("button", { name: "Cancel" }).click()
    expect(onConfirm).toHaveBeenCalledWith()
    expect(onClose).toHaveBeenCalledWith()
  })
})
