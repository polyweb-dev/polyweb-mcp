import { afterEach, describe, expect, it } from "vitest"
import { readThemePreference, resolveTheme, setThemePreference } from "./theme"

describe("theme", () => {
  afterEach(() => {
    window.localStorage.clear()
    delete document.documentElement.dataset.theme
  })

  it("defaults to System and saves a chosen appearance", () => {
    expect(readThemePreference()).toBe("system")
    setThemePreference("light")
    expect(readThemePreference()).toBe("light")
    expect(document.documentElement.dataset.theme).toBe("light")
    setThemePreference("system")
    expect(window.localStorage.getItem("polyweb:theme")).toBeNull()
  })

  it("keeps an explicit choice regardless of the system", () => {
    expect(resolveTheme("dark")).toBe("dark")
    expect(resolveTheme("light")).toBe("light")
  })
})
