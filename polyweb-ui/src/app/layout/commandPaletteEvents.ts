/**
 * The command palette listens for this window event, so any control (the
 * sidebar Find button, a page action) can open it without sharing state.
 */
export const OPEN_COMMAND_PALETTE_EVENT = "polyweb:open-command-palette"

/** Ask the mounted command palette to open. */
export function openCommandPalette(): void {
  window.dispatchEvent(new Event(OPEN_COMMAND_PALETTE_EVENT))
}

/** Keyboard hint of the palette shortcut for the current platform. */
export function commandShortcutLabel(): string {
  const platform = typeof navigator === "undefined" ? "" : navigator.platform
  return /Mac|iPhone|iPad/.test(platform) ? "⌘K" : "Ctrl K"
}
