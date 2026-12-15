import { afterEach, describe, expect, it, vi } from "vitest"
import { renderHook, waitFor } from "@testing-library/react"
import type { ReactNode } from "react"
import { ProjectScopeContext, ProjectsContext } from "@/domains/projects/state/context"
import type { ProjectsContextValue } from "@/domains/projects"
import { writeLastProject } from "@/domains/projects"
import { err, installFetchStub, ok } from "@/test/fetchMock"
import { PROJECT_ALPHA_ID, projectAccessFixture, projectFixture } from "@/test/accessFixtures"
import { useCommandItems } from "./useCommandItems"

const project = projectFixture()

function projectsValue(): ProjectsContextValue {
  return {
    accountId: "acc",
    availability: "available",
    rolloutState: "preview",
    systemAccess: null,
    projects: [project],
    reloadProjects: async () => [project],
  }
}

function wrapper({ children }: { children: ReactNode }) {
  return (
    <ProjectsContext.Provider value={projectsValue()}>
      <ProjectScopeContext.Provider value={undefined}>{children}</ProjectScopeContext.Provider>
    </ProjectsContext.Provider>
  )
}

describe("useCommandItems outside a project", () => {
  afterEach(() => {
    vi.unstubAllGlobals()
    window.localStorage.clear()
  })

  it("offers the remembered project's sections, as the sidebar does, once its access loads", async () => {
    installFetchStub((req) => {
      if (req.url === `/api/v1/projects/${PROJECT_ALPHA_ID}/access`) {
        return ok(projectAccessFixture(PROJECT_ALPHA_ID, ["project.read", "traces.read"]))
      }
      return err(404, null)
    })
    writeLastProject("acc", PROJECT_ALPHA_ID)
    const { result } = renderHook(() => useCommandItems(), { wrapper })
    await waitFor(() => expect(result.current.some((item) => item.id === "section:activity")).toBe(true))
    expect(result.current.find((item) => item.id === "section:activity")?.path).toBe(`/p/${PROJECT_ALPHA_ID}/activity`)
    expect(result.current.some((item) => item.id === "section:providers")).toBe(false)
  })

  it("offers no project sections without a remembered project", () => {
    installFetchStub(() => err(404, null))
    const { result } = renderHook(() => useCommandItems(), { wrapper })
    expect(result.current.filter((item) => item.group === "This project")).toEqual([])
  })
})
