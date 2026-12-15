import { useEffect, useRef, useState } from "react"
import { useNavigate } from "react-router"
import { Modal } from "@/shared/ui/Modal"
import { commandShortcutLabel } from "./commandPaletteEvents"
import { availableGoShortcuts, goTarget, isModifierKey, isShortcutEvent } from "./goShortcuts"
import { useCommandItems } from "./useCommandItems"

/** Open overlays that own the keyboard while shown. */
const OVERLAY_SELECTOR = "[role='dialog'], [role='alertdialog'], [role='menu']"

/** How long after G the second key still counts. */
const SEQUENCE_MS = 1500

/** Keycaps of one shortcut, as plain elements (one component per file). */
function keycaps(keys: readonly string[]) {
  return keys.map((key) => <kbd key={key} className="fs-keycap min-w-5 px-1 text-[11px]">{key}</kbd>)
}

/**
 * Global keyboard shortcuts: "G" then a letter jumps to a page the caller may
 * open (the same entries as ⌘K), and "?" shows the list. Keys typed into a
 * field, or pressed while a dialog is open, are left alone.
 */
export function KeyboardShortcuts() {
  const navigate = useNavigate()
  const items = useCommandItems()
  const [helpOpen, setHelpOpen] = useState(false)
  const pendingG = useRef(0)
  const itemsRef = useRef(items)
  useEffect(() => { itemsRef.current = items })

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (!isShortcutEvent(event) || event.repeat || isModifierKey(event.key)) return
      if (document.querySelector(OVERLAY_SELECTOR) !== null) return
      if (event.key === "?") {
        event.preventDefault()
        setHelpOpen(true)
        return
      }
      const now = Date.now()
      const isG = event.key.toLowerCase() === "g"
      if (now - pendingG.current < SEQUENCE_MS && !isG) {
        pendingG.current = 0
        const path = goTarget(itemsRef.current, event.key)
        if (path !== null) {
          event.preventDefault()
          navigate(path)
        }
        return
      }
      // G starts a chord; a second G re-arms it (g, g, o still goes to Overview).
      if (isG) pendingG.current = now
    }
    window.addEventListener("keydown", onKeyDown)
    return () => window.removeEventListener("keydown", onKeyDown)
  }, [navigate])

  const shortcuts = availableGoShortcuts(items)
  return (
    <Modal isOpen={helpOpen} onClose={() => setHelpOpen(false)} title="Keyboard shortcuts" maxWidth="sm">
      <dl className="space-y-2 text-[13px]">
        <div className="flex items-center justify-between gap-4">
          <dt>Find anything</dt>
          <dd className="flex gap-1">{keycaps(commandShortcutLabel().replace("⌘", "⌘ ").split(" "))}</dd>
        </div>
        {shortcuts.map((shortcut) => (
          <div key={shortcut.key} className="flex items-center justify-between gap-4">
            <dt>Go to {shortcut.label}</dt>
            <dd className="flex gap-1">{keycaps(["G", shortcut.key.toUpperCase()])}</dd>
          </div>
        ))}
        <div className="flex items-center justify-between gap-4">
          <dt>Show this list</dt>
          <dd className="flex gap-1">{keycaps(["?"])}</dd>
        </div>
      </dl>
    </Modal>
  )
}
