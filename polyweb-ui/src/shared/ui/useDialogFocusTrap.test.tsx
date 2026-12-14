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
 * The real dialog's order: `DialogContent` renders the body, then the close
 * button. The controls that are not tab stops (hidden, disabled, inert) sit at
 * both ends, where wrapping looks.
 */
const FORM = (
  <>
    <button type="button" hidden>Hidden</button>
    <input aria-label="Name" />
    <button type="button">Save</button>
    <button type="button" data-slot="dialog-close">Close</button>
    <button type="button" disabled>Disabled</button>
    <div inert>
      <button type="button">Inert</button>
    </div>
  </>
)

/** A close button ahead of the body, so focus entry must skip it. */
const CLOSE_FIRST = (
  <>
    <button type="button" data-slot="dialog-close">Close</button>
    <input aria-label="Name" />
    <button type="button">Save</button>
  </>
)

const button = (name: string) => screen.getByRole("button", { name })

/**
 * Press Tab (or Shift+Tab) on the focused element and return `fireEvent.keyDown`'s
 * dispatch result (`false` when the trap called `preventDefault()` to suppress
 * the browser's own Tab move, `true` when it left default navigation alone).
 */
function pressTab(options: { shiftKey?: boolean } = {}): boolean {
  return fireEvent.keyDown(document.activeElement ?? document.body, { key: "Tab", ...options })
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

  it("stops retrying focus entry after a while", () => {
    vi.useFakeTimers()
    render(<EmptyDialog />)
    vi.advanceTimersByTime(5_000)
    expect(vi.getTimerCount()).toBe(0)
  })

  it("focuses the first body control once it exists", () => {
    render(<Page>{FORM}</Page>)
    expect(screen.getByRole("textbox", { name: "Name" })).toHaveFocus()
  })

  it("skips a close button that comes before the body on entry", () => {
    render(<Page>{CLOSE_FIRST}</Page>)
    expect(screen.getByRole("textbox", { name: "Name" })).toHaveFocus()
  })

  it("focuses the first control on Tab from the last one", () => {
    render(<Page>{FORM}</Page>)
    button("Close").focus()
    expect(pressTab()).toBe(false)
    expect(screen.getByRole("textbox", { name: "Name" })).toHaveFocus()
  })

  it("focuses the last control on Shift+Tab from the first one", () => {
    render(<Page>{FORM}</Page>)
    screen.getByRole("textbox", { name: "Name" }).focus()
    expect(pressTab({ shiftKey: true })).toBe(false)
    expect(button("Close")).toHaveFocus()
  })

  it("leaves Tab alone away from the dialog's ends", () => {
    render(<Page>{FORM}</Page>)
    button("Save").focus()
    expect(pressTab()).toBe(true)
    expect(button("Save")).toHaveFocus()
    expect(pressTab({ shiftKey: true })).toBe(true)
    expect(button("Save")).toHaveFocus()

    const name = screen.getByRole("textbox", { name: "Name" })
    name.focus()
    expect(pressTab()).toBe(true)
    expect(name).toHaveFocus()

    button("Close").focus()
    expect(pressTab({ shiftKey: true })).toBe(true)
    expect(button("Close")).toHaveFocus()
  })

  it("brings escaped focus back to the first body control on Tab", () => {
    render(<Page>{CLOSE_FIRST}</Page>)
    button("Open").focus()
    expect(pressTab()).toBe(false)
    expect(screen.getByRole("textbox", { name: "Name" })).toHaveFocus()
  })

  it("leaves escaped focus on the trigger on Shift+Tab", () => {
    render(<Page>{FORM}</Page>)
    button("Open").focus()
    expect(pressTab({ shiftKey: true })).toBe(true)
    expect(button("Open")).toHaveFocus()
  })

  it("brings escaped focus to the dialog itself when it has no body control", () => {
    render(
      <Page>
        <button type="button" data-slot="dialog-close">Close</button>
      </Page>
    )
    button("Open").focus()
    expect(pressTab()).toBe(false)
    expect(screen.getByRole("dialog", { name: "Form" })).toHaveFocus()
  })

  it("keeps focus on a dialog that has no control at all", () => {
    render(<Page>{null}</Page>)
    const dialog = screen.getByRole("dialog", { name: "Form" })
    dialog.focus()
    expect(pressTab()).toBe(false)
    expect(dialog).toHaveFocus()
    expect(pressTab({ shiftKey: true })).toBe(false)
    expect(dialog).toHaveFocus()
  })

  it("ignores other keys and a Tab another handler already took", () => {
    render(<Page>{FORM}</Page>)
    button("Close").focus()
    expect(fireEvent.keyDown(button("Close"), { key: "Enter" })).toBe(true)
    expect(button("Close")).toHaveFocus()

    const taken = (event: KeyboardEvent) => event.preventDefault()
    window.addEventListener("keydown", taken, true)
    try {
      expect(pressTab()).toBe(false)
    } finally {
      window.removeEventListener("keydown", taken, true)
    }
    expect(button("Close")).toHaveFocus()
  })

  it("stops trapping Tab once the dialog is gone", () => {
    const view = render(<Page>{FORM}</Page>)
    view.rerender(<button type="button">Open</button>)
    button("Open").focus()
    expect(pressTab()).toBe(true)
    expect(button("Open")).toHaveFocus()
  })
})
