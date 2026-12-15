import type { CommandItem } from "./commandItems"

/** One "G then key" jump: the second key and the palette entry it opens. */
export interface GoShortcut {
  key: string
  label: string
  commandId: string
}

/** Jumps of the open project first, then the global pages. */
export const GO_SHORTCUTS: readonly GoShortcut[] = [
  { key: "o", label: "Overview", commandId: "section:overview" },
  { key: "p", label: "Playground", commandId: "section:playground" },
  { key: "a", label: "Activity", commandId: "section:activity" },
  { key: "u", label: "Usage", commandId: "section:usage" },
  { key: "v", label: "Providers", commandId: "section:providers" },
  { key: "k", label: "API keys", commandId: "section:apiKeys" },
  { key: "h", label: "All projects", commandId: "project:all" },
  { key: "s", label: "Provider keys", commandId: "settings:accountKeys" },
]

/** Path of the jump for `key`, when the caller may open it now (same rules as the palette). */
export function goTarget(items: readonly CommandItem[], key: string): string | null {
  const shortcut = GO_SHORTCUTS.find((entry) => entry.key === key.toLowerCase())
  if (shortcut === undefined) return null
  return items.find((item) => item.id === shortcut.commandId)?.path ?? null
}

/** Shortcuts that the caller may use now, for the cheat sheet. */
export function availableGoShortcuts(items: readonly CommandItem[]): GoShortcut[] {
  return GO_SHORTCUTS.filter((shortcut) => items.some((item) => item.id === shortcut.commandId))
}

const TEXT_ENTRY = 'input, textarea, select, [contenteditable=""], [contenteditable="true"], [role="textbox"], [role="combobox"]'

/** Keys typed into a field, composed by an IME, already handled, or with a modifier, are never shortcuts. */
export function isShortcutEvent(
  event: Pick<KeyboardEvent, "metaKey" | "ctrlKey" | "altKey" | "target"> & Partial<Pick<KeyboardEvent, "isComposing" | "defaultPrevented">>
): boolean {
  if (event.metaKey || event.ctrlKey || event.altKey) return false
  if (event.isComposing === true || event.defaultPrevented === true) return false
  const target = event.target
  if (!(target instanceof HTMLElement)) return true
  if (target.isContentEditable) return false
  return target.closest(TEXT_ENTRY) === null
}

/** Modifier keys on their own: they neither complete nor cancel a G chord. */
export function isModifierKey(key: string): boolean {
  return ["Shift", "Control", "Alt", "Meta", "CapsLock", "AltGraph"].includes(key)
}
