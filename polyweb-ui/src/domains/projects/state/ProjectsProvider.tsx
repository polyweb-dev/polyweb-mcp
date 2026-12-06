import { useCallback, useMemo } from "react"
import type { ReactNode } from "react"
import { useScopedResource } from "@/shared/lib/useScopedResource"
import { getSystemAccess, listProjects } from "../api/projectsApi"
import type { Project, SystemAccess } from "../model/types"
import { ProjectsContext } from "./context"
import type { ProjectsContextValue } from "./context"

/** Live re-check cadence of the project list: every 30 seconds and on focus. */
const PROJECTS_POLL_MS = 30_000

interface ProjectsSnapshot {
  system: SystemAccess
  list: Project[]
}

async function loadSnapshot(signal: AbortSignal): Promise<ProjectsSnapshot> {
  const [system, list] = await Promise.all([getSystemAccess(signal), listProjects(signal)])
  return { system, list }
}

/**
 * Account-scoped owner of the projects surface.
 *
 * The provider loads the live system access descriptor and the readable
 * project list once per account. A failed load resolves to `unavailable`:
 * the shell then shows an error with Retry (`reloadProjects`) on every
 * surface that needs the access descriptor or the list, instead of hiding the
 * UI. Every gate is driven by the backend, never by an account role.
 */
export function ProjectsProvider({
  accountId,
  children,
}: {
  accountId: string
  children: ReactNode
}) {
  const resource = useScopedResource<ProjectsSnapshot>({
    scopeKey: accountId,
    load: loadSnapshot,
    pollMs: PROJECTS_POLL_MS,
    retainOnRefreshError: true,
  })

  // `reload` is the hook's own stable callback (it changes only with the
  // scope), so depending on it alone keeps `reloadProjects` referentially
  // stable across polls instead of re-creating it on every load-state change.
  const { reload } = resource
  const reloadProjects = useCallback(async (): Promise<Project[] | null> => {
    const snapshot = await reload()
    return snapshot?.list ?? null
  }, [reload])

  const value = useMemo<ProjectsContextValue>(() => {
    const base = { accountId, reloadProjects }
    if (resource.status === "ready") {
      return {
        ...base,
        availability: "available",
        rolloutState: resource.data.system.rollout_state,
        systemAccess: resource.data.system,
        projects: resource.data.list,
      }
    }
    if (resource.status === "error") {
      return {
        ...base,
        availability: "unavailable",
        rolloutState: null,
        systemAccess: null,
        projects: [],
      }
    }
    return {
      ...base,
      availability: "loading",
      rolloutState: null,
      systemAccess: null,
      projects: [],
    }
  }, [accountId, resource, reloadProjects])

  return <ProjectsContext.Provider value={value}>{children}</ProjectsContext.Provider>
}
