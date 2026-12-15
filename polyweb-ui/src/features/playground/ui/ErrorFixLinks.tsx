import { Link } from "react-router"
import { useProjectScopeOptional, useProjectsOptional } from "@/domains/projects"
import { canOpenFixLink, errorFixLinks } from "../model/errorFixLinks"

/**
 * Links to the page that fixes a failed call, when its message names a cause.
 * Only pages the caller can open are offered.
 */
export function ErrorFixLinks({ error, projectId }: { error: string; projectId: string }) {
  const projects = useProjectsOptional()
  const scope = useProjectScopeOptional()
  const project = scope?.accessState.status === "ready" ? scope.accessState.data : null
  const access = { system: projects.systemAccess ?? null, project }
  const links = errorFixLinks(error, projectId).filter((link) => canOpenFixLink(link, access))
  if (links.length === 0) return null
  return (
    <p className="flex flex-wrap gap-3 text-[12px]">
      {links.map((link) => (
        <Link key={link.to} to={link.to} className="fs-link">{link.label}</Link>
      ))}
    </p>
  )
}
