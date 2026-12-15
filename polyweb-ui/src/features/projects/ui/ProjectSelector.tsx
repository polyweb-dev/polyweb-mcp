import { useEffect, useRef, useState } from "react"
import { useNavigate } from "react-router"
import { canCreateProjects, resolveLastProject, useProjectsOptional, writeLastProject } from "@/domains/projects"
import { ProjectSelectorMenu } from "./ProjectSelectorMenu"
import { ProjectSelectorTrigger } from "./ProjectSelectorTrigger"

export interface ProjectSelectorProps {
  collapsed: boolean
  onNavigate?: () => void
  /** Project of the current URL, or `null` on a global route. */
  currentProjectId: string | null
  /** Destination of one project choice; the shell keeps the current section. */
  pathForProject: (projectId: string) => string
}

/**
 * Project switcher of the sidebar.
 *
 * The control renders only once the projects surface has loaded; while it
 * loads or after a failure, the shell's main area shows the status or the
 * error with Retry. The menu lists projects by name. Choosing a project goes to the path
 * the shell builds (it keeps the current section) and remembers the choice as
 * the account's last project. Successful project page visits remember it too. Escape
 * and outside clicks dismiss the menu; Escape returns focus to the trigger.
 */
export function ProjectSelector({
  collapsed,
  onNavigate,
  currentProjectId,
  pathForProject,
}: ProjectSelectorProps) {
  const { accountId, availability, projects, reloadProjects, systemAccess } = useProjectsOptional()
  const navigate = useNavigate()
  const [open, setOpen] = useState(false)
  const navRef = useRef<HTMLElement>(null)
  const triggerRef = useRef<HTMLButtonElement>(null)
  const selectionTokenRef = useRef(0)

  useEffect(
    () => () => {
      selectionTokenRef.current += 1
    },
    []
  )

  useEffect(() => {
    if (!open) return
    const onPointerDown = (event: PointerEvent) => {
      if (navRef.current !== null && !navRef.current.contains(event.target as Node)) {
        selectionTokenRef.current += 1
        setOpen(false)
      }
    }
    document.addEventListener("pointerdown", onPointerDown)
    return () => document.removeEventListener("pointerdown", onPointerDown)
  }, [open])

  if (availability !== "available") return null

  const current = projects.find((project) => project.id === currentProjectId) ?? null
  const lastId = resolveLastProject(accountId, projects)
  const shown = current ?? projects.find((project) => project.id === lastId) ?? null
  const label = shown?.name ?? "Select project"
  const accessibleName =
    shown !== null ? `Select project (current: ${shown.name})` : "Select project"

  const dismiss = () => {
    selectionTokenRef.current += 1
    setOpen(false)
    triggerRef.current?.focus()
  }

  const toggle = () => {
    const next = !open
    if (!next) selectionTokenRef.current += 1
    setOpen(next)
    if (next) void reloadProjects()
  }

  const choose = async (projectId: string) => {
    const token = ++selectionTokenRef.current
    const allowed = await reloadProjects()
    if (token !== selectionTokenRef.current) return
    if (allowed === null || !allowed.some((project) => project.id === projectId)) return
    writeLastProject(accountId, projectId)
    setOpen(false)
    onNavigate?.()
    navigate(pathForProject(projectId))
  }

  const goToList = () => {
    selectionTokenRef.current += 1
    setOpen(false)
    onNavigate?.()
    navigate("/projects")
  }

  const createProject = () => {
    // Like goToList and choose: a slower in-flight choice must not navigate after this.
    selectionTokenRef.current += 1
    setOpen(false)
    onNavigate?.()
    navigate("/projects?new=1")
  }

  return (
    <nav
      ref={navRef}
      aria-label="Projects"
      className="relative shrink-0 px-2 pb-3"
    >
      <ProjectSelectorTrigger
        ref={triggerRef}
        collapsed={collapsed}
        open={open}
        label={label}
        accessibleName={accessibleName}
        hasProject={shown !== null}
        onToggle={toggle}
      />
      {open && (
        <ProjectSelectorMenu
          collapsed={collapsed}
          projects={[...projects].sort((a, b) => a.name.localeCompare(b.name))}
          currentId={currentProjectId}
          onChoose={(projectId) => void choose(projectId)}
          onList={goToList}
          {...(canCreateProjects(systemAccess) ? { onCreate: createProject } : {})}
          onDismiss={dismiss}
        />
      )}
    </nav>
  )
}
