import { describe, expect, it } from "vitest"
import { render, screen } from "@testing-library/react"
import { MemoryRouter } from "react-router"
import { SidebarSettingsLink } from "./SidebarSettingsLink"

describe("SidebarSettingsLink", () => {
  it("names the keys that need attention only when there are some", () => {
    const { rerender } = render(<MemoryRouter><SidebarSettingsLink collapsed={false} attention={0} /></MemoryRouter>)
    expect(screen.getByRole("link", { name: "Settings" })).toBeInTheDocument()
    rerender(<MemoryRouter><SidebarSettingsLink collapsed={false} attention={2} /></MemoryRouter>)
    expect(screen.getByRole("link", { name: "Settings, 2 keys need attention" })).toHaveAttribute("href", "/account")
  })
})
