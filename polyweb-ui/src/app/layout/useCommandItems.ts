import { useMemo } from "react"
import { getProjectAccess, resolveLastProject, useProjectScopeOptional, useProjectsOptional } from "@/domains/projects"
import type { PermissionAccess } from "@/domains/projects"
import { useScopedResource } from "@/shared/lib/useScopedResource"
import { buildCommandItems, type CommandItem, type CommandSources } from "./commandItems"

function scopeProject(scope: NonNullable<ReturnType<typeof useProjectScopeOptional>>): NonNullable<CommandSources["project"]> {
  const access = scope.accessState.status === "ready" ? scope.accessState.data : null
  return { id: scope.projectId, name: scope.project?.name ?? "", access }
}

/** The open project, else the remembered one (as the sidebar lists it), with its access once loaded. */
function useCommandProject(): CommandSources["project"] {
  const scope = useProjectScopeOptional()
  const { accountId, projects } = useProjectsOptional()
  const lastId = resolveLastProject(accountId, projects)
  const lastProject = projects.find((project) => project.id === lastId) ?? null
  const fallbackAccess = useScopedResource({
    scopeKey: `${accountId}:${lastProject?.id ?? "none"}:nav`,
    load: (signal) => getProjectAccess(lastProject?.id ?? "", signal),
    enabled: scope === null && lastProject !== null,
  })

  if (scope !== null) return scopeProject(scope)
  if (lastProject === null) return null
  const access: PermissionAccess | null = fallbackAccess.status === "ready" ? fallbackAccess.data : null
  return { id: lastProject.id, name: lastProject.name, access }
}

/** Palette entries from the live projects list, open project and permissions. */
export function useCommandItems(): CommandItem[] {
  const { projects, systemAccess } = useProjectsOptional()
  const project = useCommandProject()
  const projectId = project?.id ?? null
  const projectName = project?.name ?? ""
  const projectAccess = project?.access ?? null
  return useMemo(() => {
    const current = projectId === null ? null : { id: projectId, name: projectName, access: projectAccess }
    return buildCommandItems({ projects, project: current, systemAccess })
  }, [projects, projectId, projectName, projectAccess, systemAccess])
}
