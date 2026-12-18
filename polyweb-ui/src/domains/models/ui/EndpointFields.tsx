import { TextField } from "@/shared/ui/TextField"
import { storedKeyWillDrop, withClear, withKey, type BindingDraft, type BindingErrors } from "../model/bindingDraft"
import type { CapabilityBinding, ModelProviderPreset } from "../model/modelsTypes"
import { ModelKeySlot } from "./ModelKeySlot"

export interface EndpointFieldsProps {
  idPrefix: string
  draft: BindingDraft
  saved: CapabilityBinding | null
  preset: ModelProviderPreset | null
  errors: BindingErrors
  disabled?: boolean
  lockedKeyNote?: string
  onChange: (next: BindingDraft) => void
}

/** Endpoint URL and its write-only API key, for protocols that call an HTTP endpoint. */
export function EndpointFields({ idPrefix, draft, saved, preset, errors, disabled = false, lockedKeyNote, onChange }: EndpointFieldsProps) {
  const fallbackUrl = preset?.default_base_url ?? "https://api.example.com/v1"
  return (
    <div className="space-y-4">
      <TextField
        id={`${idPrefix}-url`} label="Endpoint URL" type="url" mono disabled={disabled} placeholder={fallbackUrl} value={draft.base_url} error={errors.base_url ?? null}
        hint={preset?.default_base_url ? `Provider default: ${preset.default_base_url}` : "Base URL of an OpenAI-compatible or Decisions-compatible API"}
        onChange={(value) => onChange({ ...draft, base_url: value })}
      />
      <ModelKeySlot
        id={`${idPrefix}-key`} saved={saved} preset={preset} value={draft.api_key} clear={draft.clear_api_key} willDropStored={storedKeyWillDrop(saved, draft)}
        disabled={disabled} lockedNote={lockedKeyNote} onChange={(value) => onChange(withKey(draft, value))} onClearChange={(clear) => onChange(withClear(draft, clear))}
      />
    </div>
  )
}
