import { fireEvent, render, screen } from "@testing-library/react"
import { MemoryRouter, Route, Routes } from "react-router"
import { describe, expect, it, vi } from "vitest"
import { KeyboardShortcuts } from "./KeyboardShortcuts"

vi.mock("./useCommandItems", () => ({
  useCommandItems: () => [
    { id: "section:overview", label: "Overview", group: "This project", path: "/p/p1" },
    { id: "section:playground", label: "Playground", group: "This project", path: "/p/p1/playground" },
  ],
}))

function renderShortcuts() {
  return render(
    <MemoryRouter initialEntries={["/"]}>
      <KeyboardShortcuts />
      <Routes>
        <Route path="/" element={<p>Home</p>} />
        <Route path="/p/p1" element={<p>Overview page</p>} />
        <Route path="/p/p1/playground" element={<p>Playground page</p>} />
      </Routes>
    </MemoryRouter>,
  )
}

describe("KeyboardShortcuts", () => {
  it("completes G then Shift+P without letting the bare Shift keydown cancel the chord", async () => {
    renderShortcuts()
    fireEvent.keyDown(window, { key: "g" })
    fireEvent.keyDown(window, { key: "Shift", shiftKey: true })
    fireEvent.keyDown(window, { key: "P", shiftKey: true })
    expect(await screen.findByText("Playground page")).toBeInTheDocument()
  })

  it("re-arms the G chord on a repeated g keypress (g, g, o)", async () => {
    renderShortcuts()
    fireEvent.keyDown(window, { key: "g" })
    fireEvent.keyDown(window, { key: "g" })
    fireEvent.keyDown(window, { key: "o" })
    expect(await screen.findByText("Overview page")).toBeInTheDocument()
  })

  it("leaves keys alone while an alert dialog or menu is open", () => {
    renderShortcuts()
    for (const role of ["alertdialog", "menu"]) {
      const overlay = document.createElement("div")
      overlay.setAttribute("role", role)
      document.body.appendChild(overlay)
      fireEvent.keyDown(window, { key: "g" })
      fireEvent.keyDown(window, { key: "o" })
      expect(screen.getByText("Home")).toBeInTheDocument()
      overlay.remove()
    }
  })
})
