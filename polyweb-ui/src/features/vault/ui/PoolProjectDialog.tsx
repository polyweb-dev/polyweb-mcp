import { useState } from "react"
import { providerIdentity, providerTypeName } from "@/domains/providers"
import { assignKeyPool, copyKeyPool } from "@/domains/vault"
import type { KeyPool, VaultKey, VaultProject } from "@/domains/vault"
import { Button } from "@/shared/ui/button"
import { Field } from "@/shared/ui/Field"
import { FormActions } from "@/shared/ui/FormActions"
import { Modal } from "@/shared/ui/Modal"
import { ProviderDialogTitle } from "@/shared/ui/ProviderDialogTitle"
import { Select } from "@/shared/ui/select"
import { TextField } from "@/shared/ui/TextField"
import { projectPlaceholder } from "./projectPicker"
import { useCatalogDisabledProviders } from "../model/useCatalogDisabledProviders"
import { SystemDisabledWarning } from "./SystemDisabledWarning"

/** Dialog title, project field label, and submit label of each mode. */
const MODE_TEXT = {
  copy: { title: "Copy to another project", projectLabel: "Copy to project", action: "Copy" },
  assign: { title: "Share with a project", projectLabel: "Project", action: "Share with project" },
} as const

function cannotSave(mode: "copy" | "assign", pending: boolean, projectId: string, name: string) {
  return pending || !projectId || (mode === "copy" && !name.trim())
}

export function PoolProjectDialog({ mode, item, pool, projects, onClose, onSaved }: {
  mode: "copy" | "assign"
  item: VaultKey
  pool: KeyPool
  projects: VaultProject[]
  onClose: () => void
  onSaved: () => void
}) {
  const text = MODE_TEXT[mode]
  const eligible = projects.filter((project) => project.available_providers.includes(item.provider_type))
  const [projectId, setProjectId] = useState(eligible[0]?.id ?? "")
  const [label, setLabel] = useState("")
  const name = label || eligible.find((project) => project.id === projectId)?.name || ""
  const [pending, setPending] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const { disabledProviders, canEditSystem } = useCatalogDisabledProviders()
  async function save() {
    setPending(true)
    setError(null)
    try {
      if (mode === "copy") await copyKeyPool(pool.id, projectId, name.trim())
      else await assignKeyPool(pool.id, projectId)
      onSaved()
    } catch {
      setError("The change did not save. Try again")
    } finally {
      setPending(false)
    }
  }
  return <Modal isOpen onClose={onClose} title={<ProviderDialogTitle providerId={providerIdentity(item.provider_type).id} title={text.title} />} maxWidth="md">
    <div className="space-y-4">
      {disabledProviders.has(item.provider_type) && (
        <SystemDisabledWarning provider={item.provider_type} canEditSystem={canEditSystem} />
      )}
      <Field id="pool-target" label={text.projectLabel} hint="Only projects where you are the provider owner">
        <Select id="pool-target" value={projectId} onValueChange={(value) => { setProjectId(value); setLabel("") }}
          options={eligible.map((project) => ({ value: project.id, label: project.name }))} placeholder={projectPlaceholder(eligible.length)} />
      </Field>
      {eligible.length === 0 && <p>You are not the provider owner of a project without {providerTypeName(item.provider_type)}</p>}
      {mode === "copy" && <><TextField id="copy-label" label="Name" type="text" value={name} onChange={setLabel} /><p>The copy has the same limits and uses the same key</p></>}
      {error && <p role="alert" className="fs-field-error">{error}</p>}
      <FormActions><Button size="form" variant="outline" onClick={onClose}>Cancel</Button><Button size="form" pending={pending} disabled={cannotSave(mode, pending, projectId, name)} onClick={() => void save()}>{text.action}</Button></FormActions>
    </div>
  </Modal>
}
