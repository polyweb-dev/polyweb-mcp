import { describe, expect, it, vi } from "vitest"
import { fireEvent, render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import type { Project } from "@/domains/projects"
import { ProjectSelectorMenu } from "./ProjectSelectorMenu"

function makeProject(overrides: Partial<Project> & { id: string; name: string }): Project {
  return {
    account_id: "acct-1",
    slug: overrides.name.toLowerCase().replace(/\s+/g, "-"),
    status: "active",
    created_by: "user-1",
    created_at: "2026-01-01T00:00:00Z",
    version: 1,
    ...overrides,
  }
}

const sampleProjects: Project[] = [
  makeProject({ id: "p-alpha", name: "Alpha Team", status: "active" }),
  makeProject({ id: "p-gamma", name: "Gamma Legacy", status: "archived" }),
]

describe("ProjectSelectorMenu", () => {
  it("focuses the first menu item on open and marks active, archived, and current rows", () => {
    render(
      <ProjectSelectorMenu
        collapsed={false}
        projects={sampleProjects}
        currentId="p-alpha"
        onChoose={vi.fn()}
        onList={vi.fn()}
        onDismiss={vi.fn()}
      />
    )

    expect(screen.getByRole("menu", { name: "Projects" })).toBeInTheDocument()
    const items = screen.getAllByRole("menuitem")
    expect(items).toHaveLength(3)

    const alphaItem = screen.getByRole("menuitem", { name: "Alpha Team" })
    const gammaItem = screen.getByRole("menuitem", { name: /Gamma Legacy.*Archived/ })
    const allItem = screen.getByRole("menuitem", { name: "All projects" })

    expect(alphaItem).toHaveFocus()
    expect(alphaItem).toHaveAttribute("aria-current", "true")
    expect(alphaItem).toHaveAttribute("title", "Alpha Team")
    expect(alphaItem).not.toHaveTextContent("Archived")

    expect(gammaItem).not.toHaveAttribute("aria-current")
    expect(gammaItem).toHaveAttribute("title", "Gamma Legacy")
    expect(gammaItem).toHaveTextContent("Archived")

    expect(allItem).not.toHaveAttribute("aria-current")
  })

  it("focuses All projects when there are no projects and still opens collapsed layout", () => {
    render(
      <ProjectSelectorMenu
        collapsed
        projects={[]}
        currentId={null}
        onChoose={vi.fn()}
        onList={vi.fn()}
        onDismiss={vi.fn()}
      />
    )

    const menu = screen.getByRole("menu", { name: "Projects" })
    expect(menu.className).toContain("left-14")
    const allItem = screen.getByRole("menuitem", { name: "All projects" })
    expect(screen.getAllByRole("menuitem")).toEqual([allItem])
    expect(allItem).toHaveFocus()
  })

  it("uses expanded positioning when not collapsed", () => {
    render(
      <ProjectSelectorMenu
        collapsed={false}
        projects={sampleProjects}
        currentId={null}
        onChoose={vi.fn()}
        onList={vi.fn()}
        onDismiss={vi.fn()}
      />
    )

    const menu = screen.getByRole("menu", { name: "Projects" })
    expect(menu.className).toContain("right-2")
    expect(menu.className).not.toContain("left-14")
  })

  it("calls onChoose with the clicked project id and onList for All projects", async () => {
    const user = userEvent.setup()
    const onChoose = vi.fn()
    const onList = vi.fn()
    render(
      <ProjectSelectorMenu
        collapsed={false}
        projects={sampleProjects}
        currentId="p-alpha"
        onChoose={onChoose}
        onList={onList}
        onDismiss={vi.fn()}
      />
    )

    await user.click(screen.getByRole("menuitem", { name: /Gamma Legacy/ }))
    expect(onChoose).toHaveBeenCalledWith("p-gamma")

    await user.click(screen.getByRole("menuitem", { name: "All projects" }))
    expect(onList).toHaveBeenCalledOnce()
  })

  it("moves focus with ArrowDown and ArrowUp and wraps around both ends", () => {
    render(
      <ProjectSelectorMenu
        collapsed={false}
        projects={sampleProjects}
        currentId="p-alpha"
        onChoose={vi.fn()}
        onList={vi.fn()}
        onDismiss={vi.fn()}
      />
    )

    const menu = screen.getByRole("menu", { name: "Projects" })
    const alphaItem = screen.getByRole("menuitem", { name: "Alpha Team" })
    const gammaItem = screen.getByRole("menuitem", { name: /Gamma Legacy/ })
    const allItem = screen.getByRole("menuitem", { name: "All projects" })

    expect(alphaItem).toHaveFocus()

    const down1 = fireEvent.keyDown(menu, { key: "ArrowDown" })
    expect(down1).toBe(false)
    expect(gammaItem).toHaveFocus()

    fireEvent.keyDown(menu, { key: "ArrowDown" })
    expect(allItem).toHaveFocus()

    // Wraps from last item back to first.
    fireEvent.keyDown(menu, { key: "ArrowDown" })
    expect(alphaItem).toHaveFocus()

    // Wraps from first item back to last on ArrowUp.
    const up1 = fireEvent.keyDown(menu, { key: "ArrowUp" })
    expect(up1).toBe(false)
    expect(allItem).toHaveFocus()

    fireEvent.keyDown(menu, { key: "ArrowUp" })
    expect(gammaItem).toHaveFocus()
  })

  it("dismisses on Escape, prevents default, and stops propagation to ancestors", () => {
    const onDismiss = vi.fn()
    const ancestorKeyDown = vi.fn()
    render(
      <div onKeyDown={ancestorKeyDown}>
        <ProjectSelectorMenu
          collapsed={false}
          projects={sampleProjects}
          currentId="p-alpha"
          onChoose={vi.fn()}
          onList={vi.fn()}
          onDismiss={onDismiss}
        />
      </div>
    )

    const menu = screen.getByRole("menu", { name: "Projects" })
    const notCancelled = fireEvent.keyDown(menu, { key: "Escape" })
    expect(notCancelled).toBe(false)
    expect(onDismiss).toHaveBeenCalledOnce()
    expect(ancestorKeyDown).not.toHaveBeenCalled()
  })

  it("ignores unrelated keys without dismissing or moving focus", () => {
    const onDismiss = vi.fn()
    render(
      <ProjectSelectorMenu
        collapsed={false}
        projects={sampleProjects}
        currentId="p-alpha"
        onChoose={vi.fn()}
        onList={vi.fn()}
        onDismiss={onDismiss}
      />
    )

    const menu = screen.getByRole("menu", { name: "Projects" })
    const alphaItem = screen.getByRole("menuitem", { name: "Alpha Team" })
    expect(alphaItem).toHaveFocus()

    const notCancelled = fireEvent.keyDown(menu, { key: "a" })
    expect(notCancelled).toBe(true)
    expect(onDismiss).not.toHaveBeenCalled()
    expect(alphaItem).toHaveFocus()
  })

  it("repro: portals the collapsed menu outside an overflow-hidden sidebar container so it is not clipped", () => {
    const { container } = render(
      <aside className="w-[56px] overflow-hidden">
        <ProjectSelectorMenu
          collapsed
          projects={sampleProjects}
          currentId="p-alpha"
          onChoose={vi.fn()}
          onList={vi.fn()}
          onDismiss={vi.fn()}
        />
      </aside>
    )

    const aside = container.querySelector("aside")
    const menu = screen.getByRole("menu", { name: "Projects" })
    expect(aside).not.toBeNull()
    expect(aside?.contains(menu)).toBe(false)
  })
})
