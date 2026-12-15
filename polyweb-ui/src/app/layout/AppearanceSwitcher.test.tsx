import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { afterEach, describe, expect, it, vi } from "vitest"
import { setThemePreference } from "@/shared/lib/theme"
import { AppearanceSwitcher } from "./AppearanceSwitcher"

describe("AppearanceSwitcher", () => {
  afterEach(() => {
    vi.restoreAllMocks()
    setThemePreference("dark")
    window.localStorage.clear()
    delete document.documentElement.dataset.theme
  })

  it("supports WAI-ARIA radiogroup roving tabIndex and arrow-key navigation", async () => {
    const user = userEvent.setup()
    render(<AppearanceSwitcher />)

    const system = screen.getByRole("radio", { name: "System" })
    const dark = screen.getByRole("radio", { name: "Dark" })
    const light = screen.getByRole("radio", { name: "Light" })

    expect(dark).toHaveAttribute("aria-checked", "true")
    expect(dark).toHaveAttribute("tabindex", "0")
    expect(system).toHaveAttribute("tabindex", "-1")
    expect(light).toHaveAttribute("tabindex", "-1")

    dark.focus()
    await user.keyboard("{ArrowRight}")
    expect(light).toHaveFocus()
    expect(light).toHaveAttribute("aria-checked", "true")
    expect(document.documentElement.dataset.theme).toBe("light")
  })

  it("retains the chosen theme across popover close/reopen when localStorage is blocked", async () => {
    const user = userEvent.setup()
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new DOMException("blocked", "SecurityError")
    })
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("blocked", "SecurityError")
    })

    const first = render(<AppearanceSwitcher />)
    await user.click(screen.getByRole("radio", { name: "Light" }))
    expect(document.documentElement.dataset.theme).toBe("light")
    first.unmount()

    render(<AppearanceSwitcher />)
    expect(screen.getByRole("radio", { name: "Light" })).toHaveAttribute("aria-checked", "true")
  })
})
