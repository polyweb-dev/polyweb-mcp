/** The appearance the person chose; System follows the operating system. */
export type ThemePreference = "system" | "dark" | "light"

const STORAGE_KEY = "polyweb:theme"
const LIGHT_QUERY = "(prefers-color-scheme: light)"

/**
 * The saved preference, or Dark (the dashboard's long-standing look) when none
 * is saved or storage is blocked. System and Light are opt-in.
 */
export function readThemePreference(): ThemePreference {
  try {
    const saved = window.localStorage.getItem(STORAGE_KEY)
    return saved === "system" || saved === "light" ? saved : "dark"
  } catch {
    return "dark"
  }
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
  try {
    if (preference === "dark") window.localStorage.removeItem(STORAGE_KEY)
    else window.localStorage.setItem(STORAGE_KEY, preference)
  } catch {
    // Blocked storage keeps the choice for this page view only.
  }
  applyTheme(preference)
}

/** Paint the saved theme at start-up and follow the system while it is chosen. */
export function startTheme(): void {
  applyTheme(readThemePreference())
  if (typeof window.matchMedia !== "function") return
  window.matchMedia(LIGHT_QUERY).addEventListener("change", () => {
    if (readThemePreference() === "system") applyTheme("system")
  })
}
