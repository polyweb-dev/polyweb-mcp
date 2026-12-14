import { useMemo } from "react"
import { useProjectScopeOptional, useProjectsOptional } from "@/domains/projects"
import { buildCommandItems, type CommandItem } from "./commandItems"

/** Palette entries from the live projects list, open project and permissions. */
export function useCommandItems(): CommandItem[] {
  const { projects, systemAccess } = useProjectsOptional()
  const scope = useProjectScopeOptional()
  return useMemo(() => {
    const access = scope?.accessState.status === "ready" ? scope.accessState.data : null
    const project = scope === null ? null : { id: scope.projectId, name: scope.project?.name ?? "", access }
    return buildCommandItems({ projects, project, systemAccess })
  }, [projects, scope, systemAccess])
}
