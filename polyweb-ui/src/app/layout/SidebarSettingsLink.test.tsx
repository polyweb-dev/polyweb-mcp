import { describe, expect, it, vi } from "vitest"
import { render, screen } from "@testing-library/react"
import { MemoryRouter } from "react-router"
import { SidebarSettingsLink } from "./SidebarSettingsLink"

const attention = vi.hoisted(() => ({ count: 0 }))
vi.mock("./useKeysNeedingAttention", async (importOriginal) => ({
  ...await importOriginal<typeof import("./useKeysNeedingAttention")>(),
  useKeysNeedingAttention: () => attention.count,
}))

describe("SidebarSettingsLink", () => {
  it("names the keys that need attention only when there are some", () => {
    const { rerender } = render(<MemoryRouter><SidebarSettingsLink collapsed={false} /></MemoryRouter>)
    expect(screen.getByRole("link", { name: "Settings" })).toBeInTheDocument()
    attention.count = 2
    rerender(<MemoryRouter><SidebarSettingsLink collapsed={false} /></MemoryRouter>)
    expect(screen.getByRole("link", { name: "Settings, 2 keys need attention" })).toHaveAttribute("href", "/account")
  })
})
