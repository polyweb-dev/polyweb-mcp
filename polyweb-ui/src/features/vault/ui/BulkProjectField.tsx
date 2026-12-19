import type { VaultProject } from "@/domains/vault"
import { Field } from "@/shared/ui/Field"
import { Select } from "@/shared/ui/select"
import { projectPlaceholder } from "./projectPicker"

/** The project picker, with why it is empty or why the choice no longer fits. */
export function BulkProjectField({ eligible, hasProjects, hasSelection, projectId, locked, onChange }: {
  eligible: readonly VaultProject[]
  hasProjects: boolean
  hasSelection: boolean
  projectId: string
  locked: boolean
  onChange: (projectId: string) => void
}) {
  // A stale choice is only worth pointing at while another project could be
  // picked; with none eligible, the paragraph below says why on its own.
  const stale = projectId !== "" && eligible.length > 0 && !eligible.some((entry) => entry.id === projectId)
  return <>
    <Field id="bulk-project" label="Project" hint="Only projects where you are the provider owner">
      <Select id="bulk-project" value={projectId} onValueChange={onChange} disabled={locked}
        options={eligible.map((entry) => ({ value: entry.id, label: entry.name }))} placeholder={projectPlaceholder(eligible.length)} />
    </Field>
    {eligible.length === 0 && hasProjects && hasSelection &&
      <p>No project allows every selected provider. Clear some providers to see more projects</p>}
    {stale && <p>Select a project available for every selected provider</p>}
  </>
}
