import { useState } from "react"
import { providerTypeName } from "@/domains/providers"
import type { VaultProject } from "@/domains/vault"
import { Checkbox } from "@/shared/ui/Checkbox"
import { Modal } from "@/shared/ui/Modal"
import { BulkDialogActions } from "./BulkDialogActions"
import { BulkProjectField } from "./BulkProjectField"
import { onlyProjectId } from "./projectPicker"
import { useProvisionRun } from "./useProvisionRun"
import { eligibleBulkProjects, ownedProviderTypes, summarizeOutcomes } from "../model/bulkPools"
import type { BulkVaultRow } from "../model/bulkPools"

function createLabelOf(count: number): string {
  return count > 1 ? `Share ${count} keys` : "Share key"
}

function projectNameOf(projects: readonly VaultProject[], projectId: string): string {
  return projects.find((project) => project.id === projectId)?.name ?? "project"
}

/**
 * One-shot pool creation across several providers for one project. Each
 * selected provider resolves to its single owned key; multi-key providers
 * are blocked by name instead of picked silently, and providers unavailable
 * to the project are reported. Providers the project already holds count as
 * satisfied. Every pool is a plain local record creation — no vendor
 * request is made.
 */
export function BulkPoolsDialog({ rows, projects, onClose, onSaved }: {
  rows: BulkVaultRow[]
  projects: readonly VaultProject[]
  onClose: () => void
  onSaved: (notice: string) => void
}) {
  const candidates = ownedProviderTypes(rows)
  const [selected, setSelected] = useState<string[]>(candidates)
  const [chosenId, setProjectId] = useState("")
  const eligible = eligibleBulkProjects(projects, selected, rows)
  // One eligible project is preselected; a choice the user made always wins.
  const projectId = chosenId || onlyProjectId(eligible)
  const projectName = projectNameOf(projects, projectId)
  const run = useProvisionRun({
    mode: "bulk", rows, projects, providerTypes: selected, projectId, projectName,
    notice: summarizeOutcomes, onClose, onSaved,
  })
  const toggle = (providerType: string) =>
    setSelected((current) =>
      current.includes(providerType) ? current.filter((entry) => entry !== providerType) : [...current, providerType]
    )
  const attempted = run.outcomes.length > 0
  const locked = run.pending || attempted
  return (
    <Modal isOpen onClose={run.dismiss} title="Share keys with a project" maxWidth="lg">
      <div className="space-y-4">
        <p>Shares your key for each selected provider with one project. Keyless providers need no API key.</p>
        <BulkProjectField eligible={eligible} hasProjects={projects.length > 0} hasSelection={selected.length > 0}
          projectId={projectId} locked={locked} onChange={setProjectId} />
        <fieldset>
          <legend className="fs-label">Providers</legend>
          <div className="flex flex-col gap-2">
            {candidates.map((providerType) => (
              <Checkbox key={providerType} label={providerTypeName(providerType)} checked={selected.includes(providerType)} disabled={locked} onChange={() => toggle(providerType)} />
            ))}
          </div>
          {candidates.length === 0 && <p>You have no keys yet. Add a key first</p>}
          {selected.length === 0 && <p role="alert" className="fs-field-error">Select at least one provider</p>}
        </fieldset>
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
          canSave={projectId !== "" && selected.length > 0}
          createLabel={createLabelOf(selected.length)}
          onDismiss={run.dismiss}
          onSave={() => void run.save()}
        />
      </div>
    </Modal>
  )
}
