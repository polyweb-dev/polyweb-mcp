import { useCallback, useEffect, useState } from "react"
import { useSearchParams } from "react-router"
import { Button } from "@/shared/ui/button"
import { EmptyState } from "@/shared/ui/EmptyState"
import { Modal } from "@/shared/ui/Modal"
import { PageHeader } from "@/shared/ui/PageHeader"
import { canCreateProjects, resolveLastProject, useProjects } from "@/domains/projects"
import { ProjectCreateForm } from "./ProjectCreateForm"
import { ProjectsTable } from "./ProjectsTable"

/**
 * Projects overview of the workspace.
 *
 * The list shows every project the caller can read. The create form appears
 * only when the live system access grants `project.create`, the permission the
 * backend enforces; it is never inferred from an account role. The blank
 * empty state keeps a self-service next step: a permitted caller sees the
 * create panel beside it, everyone else sees why no projects are visible.
 * The shell mounts it behind the workspace access gate; rendered on its own,
 * a failed load still shows an error with Retry instead of hiding the page.
 */
/** The create dialog opens from the header, the empty state, or `?new=1`. */
function useCreateDialog() {
  const [params, setParams] = useSearchParams()
  const [creating, setCreating] = useState(false)
  const requested = params.get("new") === "1"
  const setOpen = (open: boolean) => {
    setCreating(open)
    if (!open && requested) {
      setParams((previous) => {
        const next = new URLSearchParams(previous)
        next.delete("new")
        return next
      }, { replace: true })
    }
  }
  return [creating || requested, setOpen] as const
}

export function ProjectsPage() {
  const { accountId, availability, systemAccess, projects, reloadProjects } = useProjects()
  const lastProjectId = resolveLastProject(accountId, projects)
  const [creating, setCreating] = useCreateDialog()
  // A create in flight keeps the dialog open: closing it would still navigate when it lands.
  const [createPending, setCreatePending] = useState(false)
  // One close path for the backdrop, Escape and Cancel, so the guard holds for all three.
  const closeCreate = useCallback(() => {
    if (!createPending) setCreating(false)
  }, [createPending, setCreating])

  // Refresh the list on entry so membership changes made elsewhere appear.
  useEffect(() => {
    void reloadProjects()
  }, [reloadProjects])

  if (availability === "loading") {
    return (
      <p role="status" className="text-[13px] text-[var(--muted)]">
        Loading projects…
      </p>
    )
  }
  if (availability === "unavailable") {
    return (
      <div role="alert" className="space-y-3 text-[13px] text-[var(--status-danger)]">
        <p>The project list could not be loaded.</p>
        <Button type="button" size="form" variant="outline" onClick={() => void reloadProjects()}>
          Retry
        </Button>
      </div>
    )
  }

  const canCreate = canCreateProjects(systemAccess)
  const newProject = (
    <Button type="button" size="form" onClick={() => setCreating(true)}>
      New project
    </Button>
  )
  return (
    <section className="flex flex-1 flex-col">
      <PageHeader
        title="Projects"
        description="Each project has its own providers, members and API keys"
        actions={canCreate ? newProject : undefined}
      />

      {projects.length === 0 ? (
        <EmptyState
          title={canCreate ? "No projects yet" : "You are not a member of any project"}
          description={
            canCreate
              ? "Create your first project to get started."
              : "Ask a system administrator to add you"
          }
          action={canCreate ? newProject : undefined}
        />
      ) : (
        <ProjectsTable projects={projects} lastProjectId={lastProjectId} />
      )}
      {canCreate && (
        <Modal isOpen={creating} onClose={closeCreate} title="New project" maxWidth="md">
          <ProjectCreateForm onCreated={() => setCreating(false)} onCancel={closeCreate} onPendingChange={setCreatePending} />
        </Modal>
      )}
    </section>
  )
}
