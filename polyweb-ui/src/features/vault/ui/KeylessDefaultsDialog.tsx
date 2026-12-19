import { useState } from "react"
import { keylessProviderTypes, providerTypeName } from "@/domains/providers"
import type { VaultProject } from "@/domains/vault"
import { Field } from "@/shared/ui/Field"
import { Modal } from "@/shared/ui/Modal"
import { Select } from "@/shared/ui/select"
import { BulkDialogActions } from "./BulkDialogActions"
import { useProvisionRun } from "./useProvisionRun"
import { summarizeOutcomes } from "../model/bulkPools"
import type { BulkVaultRow, ProviderOutcome } from "../model/bulkPools"
import { onlyProjectId, projectPlaceholder } from "./projectPicker"

/** The preselected project, once the project list has it (it loads after the dialog opens). */
function listedProject(projects: readonly VaultProject[], projectId: string | undefined): string {
  return projectId !== undefined && projects.some((project) => project.id === projectId) ? projectId : ""
}

/**
 * One-shot provisioning of the supported keyless free-tier pools for one
 * project. For each supported keyless provider the dialog skips it when the
 * project already holds any pool of it (keyed or keyless), otherwise reuses
 * the owned keyless key or creates one with no secret, then creates the
 * pool — reruns create nothing new. Keyed pools and ownership are
 * preserved. Every call is a plain local record write — no vendor request is
 * made.
 */
export function KeylessDefaultsDialog({ rows, projects, initialProjectId, onClose, onSaved }: {
  rows: BulkVaultRow[]
  projects: readonly VaultProject[]
  /** Project to preselect, when it is one the caller may set up. */
  initialProjectId?: string
  onClose: () => void
  /** `projectId` is the project actually set up; `complete` is false after a partial run. */
  onSaved: (notice: string, result: { projectId: string; complete: boolean }) => void
}) {
  const supported = keylessProviderTypes()
  const [chosenId, setProjectId] = useState("")
  const projectId = chosenId || listedProject(projects, initialProjectId) || onlyProjectId(projects)
  const projectName = projects.find((project) => project.id === projectId)?.name ?? "project"
  const notice = (outcomes: readonly ProviderOutcome[]) =>
    outcomes.length > 0 && outcomes.every((outcome) => outcome.status === "created")
      ? `Free providers ready for ${projectName}`
      : `Free providers for ${projectName}: ${summarizeOutcomes(outcomes)}`
  const run = useProvisionRun({
    mode: "defaults", rows, projects, providerTypes: supported, projectId, projectName,
    notice, onClose, onSaved: (text, { complete }) => onSaved(text, { projectId, complete }),
  })
  const attempted = run.outcomes.length > 0
  return (
    <Modal isOpen onClose={run.dismiss} title="Free providers for a project" maxWidth="lg">
      <div className="space-y-4">
        <p>Turn on the free tiers of {supported.map(providerTypeName).join(", ")} for one project. No API key is needed, and anything already set up is reused.</p>
        <Field id="defaults-project" label="Project" hint="Only projects where you are the provider owner">
          <Select id="defaults-project" value={projectId} onValueChange={setProjectId} disabled={run.pending || attempted}
            options={projects.map((entry) => ({ value: entry.id, label: entry.name }))} placeholder={projectPlaceholder(projects.length)} />
        </Field>
        {supported.length === 0 && <p>No supported keyless providers are configured</p>}
        {attempted && (
          <ul className="space-y-1 text-[13px]">
            {run.outcomes.map((outcome) => <li key={outcome.providerType}>{outcome.message}</li>)}
          </ul>
        )}
        {run.error && <p role="alert" className="fs-field-error">{run.error}</p>}
        <BulkDialogActions
          settled={run.settled}
          canRetry={run.retryable}
          pending={run.pending}
          canSave={projectId !== "" && supported.length > 0}
          createLabel="Turn on free providers"
          onDismiss={run.dismiss}
          onSave={() => void run.save()}
        />
      </div>
    </Modal>
  )
}
