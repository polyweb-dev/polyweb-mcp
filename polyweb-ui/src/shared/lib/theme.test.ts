import { readFileSync } from "node:fs"
import path from "node:path"
import { fileURLToPath } from "node:url"
import { afterEach, describe, expect, it, vi } from "vitest"
import { readThemePreference, resolveTheme, setThemePreference, startTheme, THEME_STORAGE_KEY } from "./theme"

const indexHtml = readFileSync(path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../../index.html"), "utf8")

function stubMatchMedia(initialMatches: boolean) {
  let matches = initialMatches
  const listeners = new Set<() => void>()
  const original = Object.getOwnPropertyDescriptor(window, "matchMedia")
  const mql = {
    get matches() {
      return matches
    },
    media: "(prefers-color-scheme: light)",
    addEventListener: (_type: string, listener: () => void) => {
      listeners.add(listener)
    },
    removeEventListener: (_type: string, listener: () => void) => {
      listeners.delete(listener)
    },
  }
  Object.defineProperty(window, "matchMedia", {
    configurable: true,
    writable: true,
    value: vi.fn(() => mql),
  })
  return {
    setMatches(next: boolean) {
      matches = next
      for (const listener of listeners) listener()
    },
    restore() {
      if (original) Object.defineProperty(window, "matchMedia", original)
      else Reflect.deleteProperty(window, "matchMedia")
    },
  }
}

describe("theme", () => {
  afterEach(() => {
    vi.restoreAllMocks()
    setThemePreference("dark")
    window.localStorage.clear()
    delete document.documentElement.dataset.theme
  })

  it("keeps a choice that could not be saved even though storage still reads", () => {
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("full", "QuotaExceededError")
    })
    setThemePreference("light")
    expect(window.localStorage.getItem(THEME_STORAGE_KEY)).toBeNull()
    expect(readThemePreference()).toBe("light")
    vi.restoreAllMocks()
    setThemePreference("system")
    window.localStorage.setItem(THEME_STORAGE_KEY, "light")
    expect(readThemePreference()).toBe("light")
  })

  it("defaults to Dark and saves a chosen appearance", () => {
    expect(readThemePreference()).toBe("dark")
    setThemePreference("light")
    expect(readThemePreference()).toBe("light")
    expect(document.documentElement.dataset.theme).toBe("light")
    setThemePreference("system")
    expect(readThemePreference()).toBe("system")
    setThemePreference("dark")
    expect(window.localStorage.getItem("polyweb:theme")).toBeNull()
    expect(document.documentElement.dataset.theme).toBe("dark")
  })

  it("keeps an explicit choice regardless of the system", () => {
    expect(resolveTheme("dark")).toBe("dark")
    expect(resolveTheme("light")).toBe("light")
  })

  it("keeps the in-memory preference for this page view when localStorage is blocked", () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new DOMException("blocked", "SecurityError")
    })
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("blocked", "SecurityError")
    })

    setThemePreference("light")
    expect(document.documentElement.dataset.theme).toBe("light")
    expect(readThemePreference()).toBe("light")
  })

  it("follows live OS color-scheme changes in System mode even when localStorage is blocked", () => {
    const media = stubMatchMedia(false)
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new DOMException("blocked", "SecurityError")
    })
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("blocked", "SecurityError")
    })

    try {
      startTheme()
      setThemePreference("system")
      expect(document.documentElement.dataset.theme).toBe("dark")

      media.setMatches(true)
      expect(document.documentElement.dataset.theme).toBe("light")
    } finally {
      media.restore()
    }
  })

  it("replaces its earlier OS listener when started again, and stops on cleanup", () => {
    const media = stubMatchMedia(false)
    try {
      setThemePreference("system")
      startTheme()
      const stop = startTheme()
      media.setMatches(true)
      expect(document.documentElement.dataset.theme).toBe("light")
      stop()
      media.setMatches(false)
      expect(document.documentElement.dataset.theme).toBe("light")
    } finally {
      media.restore()
    }
  })

  it("paints the saved appearance from index.html before the app starts, with the same key", () => {
    expect(indexHtml).toContain(`localStorage.getItem("${THEME_STORAGE_KEY}")`)
    expect(indexHtml.indexOf("<script>")).toBeLessThan(indexHtml.indexOf("</head>"))
  })
})
