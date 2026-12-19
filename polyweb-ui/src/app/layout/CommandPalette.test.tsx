import { act, render, screen, waitFor } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { MemoryRouter, Route, Routes } from "react-router"
import { afterEach, describe, expect, it, vi } from "vitest"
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
  const originalGetAnimations = Element.prototype.getAnimations

  afterEach(() => {
    if (originalGetAnimations === undefined) {
      Reflect.deleteProperty(Element.prototype, "getAnimations")
    } else {
      Element.prototype.getAnimations = originalGetAnimations
    }
  })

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

  it("pairs dialog-content with dialog-overlay when open, marks both closed during exit, and cleans up after close", async () => {
    let finishExit = () => {}
    const exitFinished = new Promise<void>((resolve) => {
      finishExit = resolve
    })
    Element.prototype.getAnimations = () => [{ finished: exitFinished } as unknown as Animation]

    renderPalette()
    expect(document.querySelector('[data-slot="dialog-content"]')).toBeNull()
    expect(document.querySelector('[data-slot="dialog-overlay"]')).toBeNull()

    act(() => openCommandPalette())
    const dialog = await screen.findByRole("dialog", { name: "Find" })
    expect(dialog).toHaveAttribute("data-slot", "dialog-content")
    expect(document.querySelectorAll('[data-slot="dialog-content"]:not([data-closed])')).toHaveLength(1)
    expect(document.querySelectorAll('[data-slot="dialog-overlay"]:not([data-closed])')).toHaveLength(1)

    await userEvent.keyboard("{Escape}")
    await waitFor(() => {
      expect(document.querySelectorAll('[data-slot="dialog-content"][data-closed]')).toHaveLength(1)
    })
    expect(document.querySelectorAll('[data-slot="dialog-overlay"]:not([data-closed])')).toHaveLength(0)
    expect(document.querySelectorAll('[data-slot="dialog-overlay"][data-closed]')).toHaveLength(1)

    finishExit()
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Find" })).toBeNull())
    expect(document.querySelector('[data-slot="dialog-content"]')).toBeNull()
    expect(document.querySelector('[data-slot="dialog-overlay"]')).toBeNull()
  })

  it("repro #256: uses sentence-case section headings (no uppercase class per index.css)", async () => {
    renderPalette()
    await userEvent.keyboard("{Control>}k{/Control}")
    const dialog = await screen.findByRole("dialog", { name: "Find" })
    const uppercaseHeaders = Array.from(dialog.querySelectorAll("*")).filter((el) => el.classList.contains("uppercase"))
    expect(uppercaseHeaders).toHaveLength(0)
  })
})
