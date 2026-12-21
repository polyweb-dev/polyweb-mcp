import { Field } from "@/shared/ui/Field"
import { Select } from "@/shared/ui/select"
import { TextField } from "@/shared/ui/TextField"
import { endpointProtocols, presetBaseUrl, storedKeyWillDrop, withClear, withKey, type BindingDraft, type BindingErrors } from "../model/bindingDraft"
import { protocolLabel } from "../model/modelFormat"
import type { ActiveCapability, CapabilityBinding, ModelProviderPreset } from "../model/modelsTypes"
import { ModelKeySlot } from "./ModelKeySlot"

export interface EndpointFieldsProps {
  idPrefix: string
  capability: ActiveCapability
  draft: BindingDraft
  saved: CapabilityBinding | null
  preset: ModelProviderPreset | null
  errors: BindingErrors
  disabled?: boolean
  lockedKeyNote?: string
  onChange: (next: BindingDraft) => void
}

/** The wire protocol, prefilled by the provider and editable, so a custom URL can speak TEI or Cohere v2 too. */
function renderProtocol(props: EndpointFieldsProps) {
  const { idPrefix, capability, draft, disabled = false, onChange } = props
  const protocols = endpointProtocols(capability), id = `${idPrefix}-protocol`
  return (
    <Field id={id} label="Protocol" hint="API the endpoint speaks; picking a provider fills it in">
      <Select
        id={id} ariaLabel="Protocol" ariaDescribedBy={`${id}-hint`} value={draft.backend} disabled={disabled || protocols.length < 2}
        options={protocols.map((protocol) => ({ value: protocol, label: protocolLabel(protocol) }))}
        onValueChange={(next) => { const backend = protocols.find((protocol) => protocol === next); if (backend) onChange({ ...draft, backend }) }}
      />
    </Field>
  )
}

/** Protocol, endpoint URL, and the write-only API key, for protocols that call an HTTP endpoint. */
export function EndpointFields(props: EndpointFieldsProps) {
  const { idPrefix, capability, draft, saved, preset, errors, disabled = false, lockedKeyNote, onChange } = props
  const defaultUrl = presetBaseUrl(preset, capability)
  const hasServerDefault =
    capability === "decisions" &&
    ((draft.backend === "systemone_http" && defaultUrl === "https://openrouter.ai") ||
      (draft.backend === "gemini" && defaultUrl === "https://generativelanguage.googleapis.com/v1beta"))
  return (
    <div className="space-y-4">
      <div className="grid grid-cols-1 items-start gap-4 sm:grid-cols-[minmax(0,1fr)_minmax(0,220px)]">
        <TextField
          id={`${idPrefix}-url`} label="Endpoint URL" type="url" mono disabled={disabled} placeholder={defaultUrl ?? "https://api.example.com/v1"} value={draft.base_url}
          error={errors.base_url ?? null} hint={hasServerDefault ? `Provider default: ${defaultUrl}` : "Base URL of an OpenAI-compatible, TEI, Cohere, or Decisions-compatible API"}
          onChange={(value) => onChange({ ...draft, base_url: value })}
        />
        {renderProtocol(props)}
      </div>
      <ModelKeySlot
        id={`${idPrefix}-key`} saved={saved} preset={preset} value={draft.api_key} clear={draft.clear_api_key} willDropStored={storedKeyWillDrop(saved, draft, capability)}
        disabled={disabled} lockedNote={lockedKeyNote} onChange={(value) => onChange(withKey(draft, value))} onClearChange={(clear) => onChange(withClear(draft, clear))}
      />
    </div>
  )
}
