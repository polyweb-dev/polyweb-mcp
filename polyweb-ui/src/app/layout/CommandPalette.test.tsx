import { act, render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { MemoryRouter, Route, Routes } from "react-router"
import { describe, expect, it, vi } from "vitest"
import { CommandPalette } from "./CommandPalette"
import { openCommandPalette } from "./commandPaletteEvents"

vi.mock("./useCommandItems", () => ({
  useCommandItems: () => [
    { id: "project:a", label: "Alpha", group: "Projects", path: "/p/a" },
    { id: "page:quotas", label: "Quotas", group: "Settings", path: "/system/quotas" },
  ],
}))

function renderPalette() {
  return render(
    <MemoryRouter initialEntries={["/"]}>
      <CommandPalette />
      <Routes>
        <Route path="/" element={<p>Home</p>} />
        <Route path="/system/quotas" element={<p>Quotas page</p>} />
        <Route path="/p/a" element={<p>Alpha page</p>} />
      </Routes>
    </MemoryRouter>,
  )
}

describe("CommandPalette", () => {
  it("opens on the shared event, filters as you type and goes to the chosen entry on Enter", async () => {
    renderPalette()
    expect(screen.queryByRole("dialog", { name: "Find" })).toBeNull()
    act(() => openCommandPalette())
    const box = await screen.findByRole("combobox", { name: "Search projects, pages and actions" })
    await userEvent.type(box, "quo")
    expect(screen.getByRole("option", { name: /Quotas/ })).toHaveAttribute("aria-selected", "true")
    expect(screen.queryByRole("option", { name: /Alpha/ })).toBeNull()
    await userEvent.keyboard("{Enter}")
    expect(await screen.findByText("Quotas page")).toBeInTheDocument()
    expect(screen.queryByRole("dialog", { name: "Find" })).toBeNull()
  })

  it("toggles on Ctrl+K and says when nothing matches", async () => {
    renderPalette()
    await userEvent.keyboard("{Control>}k{/Control}")
    const box = await screen.findByRole("combobox", { name: "Search projects, pages and actions" })
    await userEvent.type(box, "zzz")
    expect(screen.getByText("No matches")).toBeInTheDocument()
  })

  it("clears the previous query when toggled closed and reopened with Ctrl+K", async () => {
    renderPalette()
    await userEvent.keyboard("{Control>}k{/Control}")
    const box = await screen.findByRole("combobox", { name: "Search projects, pages and actions" })
    await userEvent.type(box, "zzz")
    expect(box).toHaveValue("zzz")

    // Close via Ctrl+K, then reopen via Ctrl+K
    await userEvent.keyboard("{Control>}k{/Control}")
    expect(screen.queryByRole("dialog", { name: "Find" })).toBeNull()
    await userEvent.keyboard("{Control>}k{/Control}")
    expect(await screen.findByRole("combobox", { name: "Search projects, pages and actions" })).toHaveValue("")
  })

  it("does not hijack Ctrl+Shift+K (browser DevTools console shortcut)", async () => {
    renderPalette()
    await userEvent.keyboard("{Control>}{Shift>}k{/Shift}{/Control}")
    expect(screen.queryByRole("dialog", { name: "Find" })).toBeNull()
  })

  it("does not open over another dialog on Ctrl+K", async () => {
    renderPalette()
    const other = document.createElement("div")
    other.setAttribute("role", "dialog")
    document.body.appendChild(other)
    await userEvent.keyboard("{Control>}k{/Control}")
    expect(screen.queryByRole("combobox", { name: "Search projects, pages and actions" })).toBeNull()
    other.remove()
  })

  it("repro #256: uses sentence-case section headings (no uppercase class per index.css)", async () => {
    renderPalette()
    await userEvent.keyboard("{Control>}k{/Control}")
    const dialog = await screen.findByRole("dialog", { name: "Find" })
    const uppercaseHeaders = Array.from(dialog.querySelectorAll("*")).filter((el) => el.classList.contains("uppercase"))
    expect(uppercaseHeaders).toHaveLength(0)
  })
})
