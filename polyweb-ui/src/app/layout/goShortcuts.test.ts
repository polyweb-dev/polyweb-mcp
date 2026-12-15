import { describe, expect, it } from "vitest"
import type { CommandItem } from "./commandItems"
import { availableGoShortcuts, goTarget, isModifierKey, isShortcutEvent } from "./goShortcuts"

const ITEMS: CommandItem[] = [
  { id: "section:overview", label: "Overview", group: "This project", path: "/p/p1" },
  { id: "section:playground", label: "Playground", group: "This project", path: "/p/p1/playground" },
  { id: "project:all", label: "All projects", group: "Projects", path: "/projects" },
]

describe("goShortcuts", () => {
  it("jumps only to pages the caller may open", () => {
    expect(goTarget(ITEMS, "o")).toBe("/p/p1")
    expect(goTarget(ITEMS, "P")).toBe("/p/p1/playground")
    expect(goTarget(ITEMS, "a")).toBeNull()
    expect(goTarget(ITEMS, "z")).toBeNull()
    expect(availableGoShortcuts(ITEMS).map((entry) => entry.key)).toEqual(["o", "p", "h"])
  })

  it("ignores keys typed into fields or pressed with a modifier", () => {
    const input = document.createElement("input")
    const base = { metaKey: false, ctrlKey: false, altKey: false }
    expect(isShortcutEvent({ ...base, target: document.body })).toBe(true)
    expect(isShortcutEvent({ ...base, target: input })).toBe(false)
    expect(isShortcutEvent({ ...base, metaKey: true, target: document.body })).toBe(false)
  })

  it("ignores keys pressed inside a nested contenteditable child or ARIA textbox", () => {
    const editable = document.createElement("div")
    editable.setAttribute("contenteditable", "true")
    const child = document.createElement("span")
    editable.appendChild(child)
    const textbox = document.createElement("div")
    textbox.setAttribute("role", "textbox")
    const base = { metaKey: false, ctrlKey: false, altKey: false }

    expect(isShortcutEvent({ ...base, target: child })).toBe(false)
    expect(isShortcutEvent({ ...base, target: textbox })).toBe(false)
  })

  it("ignores IME composition and keys another handler already took, and treats bare modifiers apart", () => {
    const base = { metaKey: false, ctrlKey: false, altKey: false, target: document.body }
    expect(isShortcutEvent({ ...base, isComposing: true })).toBe(false)
    expect(isShortcutEvent({ ...base, defaultPrevented: true })).toBe(false)
    expect(isModifierKey("Shift")).toBe(true)
    expect(isModifierKey("p")).toBe(false)
  })
})
