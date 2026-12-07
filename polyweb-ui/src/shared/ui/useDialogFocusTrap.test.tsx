import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { fireEvent, render, screen } from "@testing-library/react"
import type { ReactNode } from "react"
import { useDialogFocusTrap } from "./useDialogFocusTrap"

/** A dialog whose body never renders a control, so focus entry keeps retrying. */
function EmptyDialog() {
  const ref = useDialogFocusTrap()
  return <div ref={ref} role="dialog" aria-label="Empty" tabIndex={-1} />
}

/** The trigger outside the dialog, then a dialog that renders `children`. */
function Page({ children }: { children: ReactNode }) {
  const ref = useDialogFocusTrap()
  return (
    <>
      <button type="button">Open</button>
      <div ref={ref} role="dialog" aria-label="Form" tabIndex={-1}>
        {children}
      </div>
    </>
  )
}

/**
 * The usual dialog: a close button rendered before the body's controls. The
 * controls that are not tab stops sit at both ends, where wrapping looks.
 */
const FORM = (
  <>
    <button type="button" hidden>Hidden</button>
    <button type="button" data-slot="dialog-close">Close</button>
    <input aria-label="Name" />
    <button type="button">Save</button>
    <button type="button" disabled>Disabled</button>
    <div inert>
      <button type="button">Inert</button>
    </div>
  </>
)

const button = (name: string) => screen.getByRole("button", { name })

/** Press Tab (or Shift+Tab) on the focused element. */
function pressTab(options: { shiftKey?: boolean } = {}): void {
  fireEvent.keyDown(document.activeElement ?? document.body, { key: "Tab", ...options })
}

describe("useDialogFocusTrap", () => {
  beforeEach(() => {
    // jsdom lays nothing out; give every shown element one box so it counts as
    // reachable, and a hidden one none, as a browser does.
    vi.spyOn(HTMLElement.prototype, "getClientRects").mockImplementation(function (this: HTMLElement) {
      const rects = this.closest("[hidden]") === null ? [new DOMRect(0, 0, 10, 10)] : []
      return rects as unknown as DOMRectList
    })
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  it("cancels the pending focus retry on unmount", () => {
    vi.useFakeTimers()
    const view = render(<EmptyDialog />)
    vi.advanceTimersByTime(40)
    expect(vi.getTimerCount()).toBe(1)

    view.unmount()
    expect(vi.getTimerCount()).toBe(0)
  })

  it("stops retrying once the entry attempts are spent", () => {
    vi.useFakeTimers()
    render(<EmptyDialog />)
    vi.advanceTimersByTime(10 * 16)
    expect(vi.getTimerCount()).toBe(1)

    vi.advanceTimersByTime(16)
    expect(vi.getTimerCount()).toBe(0)
    expect(screen.getByRole("dialog", { name: "Empty" })).not.toHaveFocus()
  })

  it("focuses the first body control, not the close button, once it exists", () => {
    render(<Page>{FORM}</Page>)
    expect(screen.getByRole("textbox", { name: "Name" })).toHaveFocus()
  })

  it("wraps Tab from the last control to the first", () => {
    render(<Page>{FORM}</Page>)
    button("Save").focus()
    pressTab()
    expect(button("Close")).toHaveFocus()
  })

  it("wraps Shift+Tab from the first control to the last", () => {
    render(<Page>{FORM}</Page>)
    button("Close").focus()
    pressTab({ shiftKey: true })
    expect(button("Save")).toHaveFocus()
  })

  it("leaves Tab alone away from the dialog's ends", () => {
    render(<Page>{FORM}</Page>)
    const name = screen.getByRole("textbox", { name: "Name" })
    pressTab()
    expect(name).toHaveFocus()
    pressTab({ shiftKey: true })
    expect(name).toHaveFocus()

    button("Close").focus()
    pressTab()
    expect(button("Close")).toHaveFocus()

    button("Save").focus()
    pressTab({ shiftKey: true })
    expect(button("Save")).toHaveFocus()
  })

  it("brings escaped focus back to the first body control on Tab", () => {
    render(<Page>{FORM}</Page>)
    button("Open").focus()
    pressTab()
    expect(screen.getByRole("textbox", { name: "Name" })).toHaveFocus()
  })

  it("leaves escaped focus on the trigger on Shift+Tab", () => {
    render(<Page>{FORM}</Page>)
    button("Open").focus()
    pressTab({ shiftKey: true })
    expect(button("Open")).toHaveFocus()
  })

  it("brings escaped focus to the dialog itself when it has no body control", () => {
    render(
      <Page>
        <button type="button" data-slot="dialog-close">Close</button>
      </Page>
    )
    button("Open").focus()
    pressTab()
    expect(screen.getByRole("dialog", { name: "Form" })).toHaveFocus()
  })

  it("keeps focus on a dialog that has no control at all", () => {
    render(<Page>{null}</Page>)
    const dialog = screen.getByRole("dialog", { name: "Form" })
    dialog.focus()
    pressTab()
    expect(dialog).toHaveFocus()
    pressTab({ shiftKey: true })
    expect(dialog).toHaveFocus()
  })

  it("ignores other keys and a Tab another handler already took", () => {
    render(<Page>{FORM}</Page>)
    button("Save").focus()
    fireEvent.keyDown(button("Save"), { key: "Enter" })
    expect(button("Save")).toHaveFocus()

    const taken = (event: KeyboardEvent) => event.preventDefault()
    window.addEventListener("keydown", taken, true)
    try {
      pressTab()
    } finally {
      window.removeEventListener("keydown", taken, true)
    }
    expect(button("Save")).toHaveFocus()
  })

  it("stops trapping Tab once the dialog is gone", () => {
    const view = render(<Page>{FORM}</Page>)
    view.rerender(<button type="button">Open</button>)
    button("Open").focus()
    pressTab()
    expect(button("Open")).toHaveFocus()
  })
})
