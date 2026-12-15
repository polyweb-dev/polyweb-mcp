import { ChevronLeft } from "lucide-react"
import { Link } from "react-router"
import { cn } from "cn"
import { resolveLastProject, useProjectsOptional } from "@/domains/projects"
import { PROJECTS_PATH, projectPath } from "../routes"

interface SettingsBackProps {
  collapsed: boolean
  onNavigate?: () => void
}

/**
 * Head of the Settings sidebar: a way back to the remembered project (or the
 * project list) and the area title. Settings is a place you visit and leave,
 * so the way out always sits where the project switcher normally is.
 */
export function SettingsBack({ collapsed, onNavigate }: SettingsBackProps) {
  const { accountId, projects } = useProjectsOptional()
  const lastId = resolveLastProject(accountId, projects)
  const last = projects.find((project) => project.id === lastId) ?? null
  const destination = last === null ? PROJECTS_PATH : projectPath(last.id)
  const label = last === null ? "Back to projects" : `Back to ${last.name}`

  return (
    <div className="shrink-0 px-2 pb-2">
      <Link
        to={destination}
        onClick={onNavigate}
        aria-label={label}
        title={collapsed ? label : undefined}
        className={cn(
          "flex h-8 items-center rounded-md text-[13px] text-[var(--muted)] transition-colors hover:bg-[var(--raised)]/60 hover:text-[var(--text-strong)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--signal)]",
          collapsed ? "justify-center" : "gap-1.5 px-1.5"
        )}
      >
        <ChevronLeft aria-hidden="true" className="size-4 shrink-0" strokeWidth={1.75} />
        {!collapsed && <span className="truncate">{label}</span>}
      </Link>
      {!collapsed && (
        <h2 className="px-2.5 pt-3 text-[15px] font-medium text-[var(--text-strong)]">Settings</h2>
      )}
    </div>
  )
}
