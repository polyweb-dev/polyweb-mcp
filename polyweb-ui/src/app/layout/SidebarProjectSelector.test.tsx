import { afterEach, describe, expect, it, vi } from "vitest"
import { act, render, screen, waitFor, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { MemoryRouter, Route, Routes, useLocation } from "react-router"
import { err, installFetchStub, ok } from "@/test/fetchMock"
import { ProjectsProvider, lastProjectKey } from "@/domains/projects"
import { ProjectSelector } from "@/features/projects"
import { parseProjectPath, projectIdFromPath, projectPath } from "../routes"

const P_A = { id: "aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa", account_id: "acc", name: "Alpha", slug: "alpha", status: "active", created_by: "u", created_at: "t", version: 1 }
const P_B = { id: "bbbbbbbb-2222-4222-8222-bbbbbbbbbbbb", account_id: "acc", name: "Beta", slug: "beta", status: "archived", created_by: "u", created_at: "t", version: 1 }

/** Mirror of the shell wiring: the URL project and a section-keeping path builder. */
function SelectorAtRoute() {
  const { pathname } = useLocation()
  const section = parseProjectPath(pathname)?.section ?? "overview"
  return (
    <ProjectSelector
      collapsed={false}
      currentProjectId={projectIdFromPath(pathname)}
      pathForProject={(id) => projectPath(id, section)}
    />
  )
}

function PathProbe() {
  const { pathname } = useLocation()
  return <div data-testid="path">{pathname}</div>
}

function mountSelector(route: string) {
  return render(
    <MemoryRouter initialEntries={[route]}>
      <ProjectsProvider accountId="acc">
        <Routes>
          <Route path="*" element={<><SelectorAtRoute /><PathProbe /></>} />
        </Routes>
      </ProjectsProvider>
    </MemoryRouter>
  )
}

function renderSelector(route: string, systemOk = true, projects: unknown[] = [P_A, P_B]) {
  installFetchStub((req) => {
    if (req.url === "/api/v1/system/access") {
      return systemOk ? ok({ rollout_state: "preview", permissions: [] }) : err(404, null)
    }
    if (req.url === "/api/v1/projects?include_archived=true") return ok(projects)
    return err(404, null)
  })
  return mountSelector(route)
}

describe("ProjectSelector", () => {
  afterEach(() => {
    vi.unstubAllGlobals()
    window.localStorage.clear()
  })

  it("renders nothing while the projects surface is unavailable", async () => {
    renderSelector("/playground", false)
    await waitFor(() => expect(screen.queryByRole("navigation", { name: "Projects" })).toBeNull())
  })

  it("lists projects with a lettered mark and full name and keeps the members section", async () => {
    const user = userEvent.setup()
    renderSelector(`/p/${P_A.id}/members`)
    const nav = await screen.findByRole("navigation", { name: "Projects" })
    expect(nav).toBeInTheDocument()

    const trigger = screen.getByRole("button", { name: "Select project (current: Alpha)" })
    expect(trigger).toHaveTextContent("Alpha")
    const mark = trigger.querySelector('span[aria-hidden="true"]')
    expect(mark?.textContent).toBe("A")
    expect(screen.queryByText("Project · Preview")).toBeNull()

    await user.click(trigger)
    const menu = screen.getByRole("menu", { name: "Projects" })
    const current = within(menu).getByRole("menuitem", { name: /Alpha/ })
    expect(current).toHaveAttribute("aria-current", "true")
    expect(current.querySelector("svg")).not.toBeNull()
    const archived = within(menu).getByRole("menuitem", { name: /Beta/ })
    expect(archived).toHaveTextContent("Archived")
    expect(archived).not.toHaveTextContent("ARCHIVED")
    expect(archived).not.toHaveAttribute("aria-current")
    expect(within(menu).getAllByRole("menuitem").at(-1)).toHaveTextContent("All projects")

    await user.click(archived)
    await waitFor(() =>
      expect(screen.getByTestId("path").textContent).toBe(`/p/${P_B.id}/members`)
    )
  })

  it("lists projects by name and keeps each full name as the row tooltip", async () => {
    const user = userEvent.setup()
    const zeta = { ...P_A, id: "cccccccc-3333-4333-8333-cccccccccccc", name: "Zeta research workspace", slug: "zeta" }
    renderSelector("/playground", true, [zeta, P_B, P_A])
    await user.click(await screen.findByRole("button", { name: /Select project/ }))
    const menu = screen.getByRole("menu", { name: "Projects" })
    const names = within(menu).getAllByRole("menuitem").map((item) => item.getAttribute("title"))
    expect(names).toEqual(["Alpha", "Beta", "Zeta research workspace", null])
  })

  it("keeps the API keys section on a switch and remembers only the explicit choice", async () => {
    const user = userEvent.setup()
    renderSelector(`/p/${P_A.id}/api-keys`)
    await screen.findByRole("navigation", { name: "Projects" })
    expect(window.localStorage.getItem(lastProjectKey("acc"))).toBeNull()

    await user.click(screen.getByRole("button", { name: /Select project/ }))
    await user.click(screen.getByRole("menuitem", { name: /Beta/ }))
    await waitFor(() =>
      expect(screen.getByTestId("path").textContent).toBe(`/p/${P_B.id}/api-keys`)
    )
    expect(window.localStorage.getItem(lastProjectKey("acc"))).toBe(P_B.id)
  })

  it("names the trigger with the current project for assistive tech", async () => {
    renderSelector(`/p/${P_A.id}`)
    const trigger = await screen.findByRole("button", {
      name: "Select project (current: Alpha)",
    })
    expect(trigger).toBeInTheDocument()
  })

  it("closes the menu on Escape and returns focus to the trigger", async () => {
    const user = userEvent.setup()
    renderSelector("/playground")
    const trigger = await screen.findByRole("button", { name: /Select project/ })
    await user.click(trigger)
    const menu = await screen.findByRole("menu", { name: "Projects" })
    await waitFor(() => expect(menu.contains(document.activeElement)).toBe(true))
    await user.keyboard("{Escape}")
    await waitFor(() =>
      expect(screen.queryByRole("menu", { name: "Projects" })).toBeNull()
    )
    expect(document.activeElement).toBe(trigger)
  })

  it("closes the menu on an outside click", async () => {
    const user = userEvent.setup()
    renderSelector("/playground")
    await user.click(await screen.findByRole("button", { name: /Select project/ }))
    await screen.findByRole("menu", { name: "Projects" })
    await user.click(document.body)
    await waitFor(() =>
      expect(screen.queryByRole("menu", { name: "Projects" })).toBeNull()
    )
  })

  it("navigates to the project root from a non-project route and to the list", async () => {
    const user = userEvent.setup()
    renderSelector("/playground")
    await screen.findByRole("navigation", { name: "Projects" })
    await user.click(screen.getByRole("button", { name: /Select project/ }))
    await user.click(screen.getByRole("menuitem", { name: /Alpha/ }))
    await waitFor(() =>
      expect(screen.getByTestId("path").textContent).toBe(`/p/${P_A.id}`)
    )
    await user.click(screen.getByRole("button", { name: /Select project/ }))
    await user.click(screen.getByRole("menuitem", { name: "All projects" }))
    await waitFor(() => expect(screen.getByTestId("path").textContent).toBe("/projects"))
  })

  it("refreshes the project list on open and blocks selecting a removed project", async () => {
    const user = userEvent.setup()
    let allowed = [P_A, P_B]
    installFetchStub((req) => {
      if (req.url === "/api/v1/system/access") {
        return ok({ rollout_state: "preview", permissions: [] })
      }
      if (req.url === "/api/v1/projects?include_archived=true") return ok(allowed)
      return err(404, null)
    })
    mountSelector(`/p/${P_A.id}`)

    const trigger = await screen.findByRole("button", { name: "Select project (current: Alpha)" })
    // Member loses access to Beta in another admin session before opening the switcher.
    allowed = [P_A]

    await user.click(trigger)
    const menu = await screen.findByRole("menu", { name: "Projects" })
    await waitFor(() => expect(within(menu).queryByRole("menuitem", { name: /Beta/ })).toBeNull())
    expect(within(menu).getByRole("menuitem", { name: /Alpha/ })).toBeInTheDocument()
  })

  it("blocks selecting a project whose access was revoked while the menu was already open", async () => {
    const user = userEvent.setup()
    let allowed = [P_A, P_B]
    installFetchStub((req) => {
      if (req.url === "/api/v1/system/access") {
        return ok({ rollout_state: "preview", permissions: [] })
      }
      if (req.url === "/api/v1/projects?include_archived=true") return ok(allowed)
      return err(404, null)
    })
    mountSelector(`/p/${P_A.id}`)

    const trigger = await screen.findByRole("button", { name: "Select project (current: Alpha)" })
    await user.click(trigger)
    const menu = await screen.findByRole("menu", { name: "Projects" })
    const betaItem = within(menu).getByRole("menuitem", { name: /Beta/ })

    // Access is revoked while the menu is open; clicking the stale Beta item must not navigate.
    allowed = [P_A]
    await user.click(betaItem)

    await waitFor(() => expect(within(menu).queryByRole("menuitem", { name: /Beta/ })).toBeNull())
    expect(screen.getByTestId("path").textContent).toBe(`/p/${P_A.id}`)
    expect(window.localStorage.getItem(lastProjectKey("acc"))).toBeNull()
  })

  it("does not navigate with stale projects when reload fails during selection", async () => {
    const user = userEvent.setup()
    let failProjectsReload = false
    let failedCalls = 0
    installFetchStub((req) => {
      if (req.url === "/api/v1/system/access") {
        return ok({ rollout_state: "preview", permissions: [] })
      }
      if (req.url === "/api/v1/projects?include_archived=true") {
        if (failProjectsReload) {
          failedCalls += 1
          return err(500, { detail: "unavailable" })
        }
        return ok([P_A, P_B])
      }
      return err(404, null)
    })
    mountSelector(`/p/${P_A.id}`)

    const trigger = await screen.findByRole("button", { name: "Select project (current: Alpha)" })
    await user.click(trigger)
    const menu = await screen.findByRole("menu", { name: "Projects" })
    const betaItem = within(menu).getByRole("menuitem", { name: /Beta/ })

    failProjectsReload = true
    await user.click(betaItem)

    await waitFor(() => expect(failedCalls).toBe(1))
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0))
    })
    expect(screen.getByTestId("path").textContent).toBe(`/p/${P_A.id}`)
    expect(window.localStorage.getItem(lastProjectKey("acc"))).toBeNull()
  })

  it("cancels a pending project selection if the menu is dismissed before reload settles", async () => {
    const user = userEvent.setup()
    let deferReload = false
    const deferred: { release: (() => void) | null } = { release: null }
    installFetchStub((req) => {
      if (req.url === "/api/v1/system/access") {
        return ok({ rollout_state: "preview", permissions: [] })
      }
      if (req.url === "/api/v1/projects?include_archived=true") {
        if (deferReload) {
          return new Promise<Response>((resolve) => {
            deferred.release = () => resolve(ok([{ ...P_A, name: "Alpha refreshed" }, P_B]))
          })
        }
        return ok([P_A, P_B])
      }
      return err(404, null)
    })
    mountSelector(`/p/${P_A.id}`)

    const trigger = await screen.findByRole("button", { name: "Select project (current: Alpha)" })
    await user.click(trigger)
    const menu = await screen.findByRole("menu", { name: "Projects" })
    const betaItem = within(menu).getByRole("menuitem", { name: /Beta/ })

    deferReload = true
    await user.click(betaItem)
    await waitFor(() => expect(deferred.release).not.toBeNull())

    await user.keyboard("{Escape}")
    await waitFor(() => expect(screen.queryByRole("menu", { name: "Projects" })).toBeNull())

    deferred.release?.()
    await screen.findByRole("button", { name: "Select project (current: Alpha refreshed)" })
    expect(screen.getByTestId("path").textContent).toBe(`/p/${P_A.id}`)
    expect(window.localStorage.getItem(lastProjectKey("acc"))).toBeNull()
  })
})
