/** The appearance the person chose; System follows the operating system. */
export type ThemePreference = "system" | "dark" | "light"

export const THEME_STORAGE_KEY = "polyweb:theme"
const LIGHT_QUERY = "(prefers-color-scheme: light)"

/**
 * The choice made on this page view. It answers when storage is blocked, so
 * System keeps following the OS and the menu keeps showing the choice.
 */
let current: ThemePreference = "dark"
// Set when the last choice could not be saved, so stale storage cannot undo it.
let inMemoryOnly = false
let stopFollowing: (() => void) | null = null

function parse(saved: string | null): ThemePreference {
  return saved === "system" || saved === "light" ? saved : "dark"
}

/**
 * The saved preference, or Dark (the dashboard's long-standing look) when none
 * is saved. When storage is blocked, the choice made on this page view.
 */
export function readThemePreference(): ThemePreference {
  if (inMemoryOnly) return current
  try {
    current = parse(window.localStorage.getItem(THEME_STORAGE_KEY))
  } catch {
    // Blocked storage: keep the in-memory choice.
  }
  return current
}

/** The theme to paint now: the choice, or the system's for System. */
export function resolveTheme(preference: ThemePreference): "dark" | "light" {
  if (preference !== "system") return preference
  return typeof window.matchMedia === "function" && window.matchMedia(LIGHT_QUERY).matches ? "light" : "dark"
}

/** Paint the theme on the document root, where the color tokens switch. */
export function applyTheme(preference: ThemePreference): void {
  document.documentElement.dataset.theme = resolveTheme(preference)
}

/** Save and paint a new preference. */
export function setThemePreference(preference: ThemePreference): void {
  current = preference
  try {
    if (preference === "dark") window.localStorage.removeItem(THEME_STORAGE_KEY)
    else window.localStorage.setItem(THEME_STORAGE_KEY, preference)
    inMemoryOnly = false
  } catch {
    // Full or blocked storage keeps the choice for this page view only.
    inMemoryOnly = true
  }
  applyTheme(preference)
}

/**
 * Paint the saved theme at start-up and follow the system while it is chosen.
 * Returns a cleanup; calling it again replaces the earlier listener.
 */
export function startTheme(): () => void {
  stopFollowing?.()
  applyTheme(readThemePreference())
  if (typeof window.matchMedia !== "function") {
    stopFollowing = null
    return () => {}
  }
  const query = window.matchMedia(LIGHT_QUERY)
  const follow = () => {
    if (readThemePreference() === "system") applyTheme("system")
  }
  query.addEventListener("change", follow)
  const stop = () => {
    query.removeEventListener("change", follow)
    if (stopFollowing === stop) stopFollowing = null
  }
  stopFollowing = stop
  return stop
}
