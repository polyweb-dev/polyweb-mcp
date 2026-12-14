import { afterEach, describe, expect, it } from "vitest"
import { readThemePreference, resolveTheme, setThemePreference } from "./theme"

describe("theme", () => {
  afterEach(() => {
    window.localStorage.clear()
    delete document.documentElement.dataset.theme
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
})
