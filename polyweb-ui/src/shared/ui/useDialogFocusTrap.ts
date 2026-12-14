import { useEffect, useRef } from "react"

/** Everything a keyboard user can land on inside the dialog. */
const FOCUSABLE_SELECTOR = [
  "a[href]",
  "button:not([disabled])",
  "input:not([disabled])",
  "select:not([disabled])",
  "textarea:not([disabled])",
  '[tabindex]:not([tabindex="-1"])',
].join(",")

/** Visible dialogs put the first control within a frame or two. */
const ENTRY_ATTEMPTS = 12
const ENTRY_RETRY_MS = 16

/** A hidden or inert control is not a tab stop, however focusable its tag is. */
function isReachable(element: HTMLElement): boolean {
  return element.getClientRects().length > 0 && !element.closest("[inert]")
}

/** The dialog's tab stops in order; `querySelectorAll` never returns the container itself. */
function focusablesIn(container: HTMLElement): HTMLElement[] {
  return Array.from(container.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR)).filter(isReachable)
}

/**
 * The control focus enters on open: the first body control. The close button
 * is skipped wherever it sits (DialogContent renders it after the body), so
 * focus starts on the content the user opened the dialog to read.
 */
function entryTarget(container: HTMLElement): HTMLElement | null {
  return focusablesIn(container).find((element) => element.dataset.slot !== "dialog-close") ?? null
}

/** Escaped focus re-enters at the dialog's first body control, else the dialog itself. */
function focusEntryOrContainer(container: HTMLElement): void {
  (entryTarget(container) ?? container).focus()
}

/**
 * The control Tab wraps to from `active`: the first one when Tab leaves the
 * last, the last one when Shift+Tab leaves the first, otherwise none.
 */
function wrapTarget(elements: readonly HTMLElement[], active: Element, backwards: boolean): HTMLElement | undefined {
  const [from, to] = backwards ? [elements[0], elements.at(-1)] : [elements.at(-1), elements[0]]
  return active === from ? to : undefined
}

/**
 * Wraps Tab at both ends of the dialog and cancels the browser's own Tab move
 * whenever the trap moves or holds focus. The only way a background element is
 * the active one while the dialog is open is that focus escaped, and the
 * previously focused node is the dialog's trigger — so restoring to it is
 * exactly the pre-open state and the browser continues from there.
 */
function wrapTab(container: HTMLElement, event: KeyboardEvent): void {
  const active = document.activeElement
  if (active instanceof HTMLElement && container.contains(active)) {
    const elements = focusablesIn(container)
    const target = elements.length === 0 ? container : wrapTarget(elements, active, event.shiftKey)
    if (target === undefined) return
    event.preventDefault()
    target.focus()
  } else if (!event.shiftKey) {
    event.preventDefault()
    focusEntryOrContainer(container)
  }
}

/**
 * Moves focus to the dialog's first control. The body's controls do not exist
 * on the frame the popup mounts, so this retries briefly; a timer rather than
 * `requestAnimationFrame` because frames do not run in a backgrounded
 * document, where the dialog is otherwise perfectly usable. Every retry hands
 * its timer to `schedule`, so the owner can cancel the pending one on close or
 * unmount.
 */
function focusEntry(container: HTMLElement, schedule: (timer: number) => void): void {
  const attempt = (remaining: number): void => {
    if (!document.contains(container)) return
    const target = entryTarget(container)
    if (target !== null) {
      target.focus()
      return
    }
    if (remaining <= 1) return
    schedule(window.setTimeout(() => attempt(remaining - 1), ENTRY_RETRY_MS))
  }
  attempt(ENTRY_ATTEMPTS)
}

/**
 * Keyboard containment for a modal dialog (APPROVED F7 scope): focus enters the
 * dialog when it opens and cannot be tabbed out to the page behind it.
 *
 * Returns a callback ref for the dialog element, because the dialog primitive
 * mounts its popup without the dialog body: the callback fires on the bare
 * popup, so the move to the content is retried until the body's controls
 * exist. Tab wrapping is installed once and reads the element through a ref, so
 * the listener survives every content re-render.
 *
 * Escape, the close button, and focus restoration to the trigger remain the
 * dialog primitive's responsibility.
 */
export function useDialogFocusTrap(): (node: HTMLElement | null) => void {
  const containerRef = useRef<HTMLElement | null>(null)
  const timerRef = useRef(0)
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      const container = containerRef.current
      if (event.key !== "Tab" || event.defaultPrevented || container === null) return
      wrapTab(container, event)
    }
    document.addEventListener("keydown", onKeyDown, true)
    return () => {
      document.removeEventListener("keydown", onKeyDown, true)
      window.clearTimeout(timerRef.current)
    }
  }, [])
  return (node) => {
    containerRef.current = node
    window.clearTimeout(timerRef.current)
    timerRef.current = 0
    if (node === null) return
    focusEntry(node, (timer) => {
      timerRef.current = timer
    })
  }
}
