import { NumericField } from "@/shared/ui/NumericField"
import {
  applyMode, applyPreset, findPreset, presetsFor, usesEndpoint, type BindingDraft, type BindingErrors,
} from "../model/bindingDraft"
import { DEPLOYMENT_MODES, type ActiveCapability, type CapabilityBinding, type ModelProviderPreset } from "../model/modelsTypes"
import { DeploymentModeCards } from "./DeploymentModeCards"
import { EndpointFields } from "./EndpointFields"
import { ProviderChips } from "./ProviderChips"

interface CapabilityBindingEditorProps {
  idPrefix: string
  capability: ActiveCapability
  draft: BindingDraft
  /** The saved binding, whose stored key the draft may keep; null for a new override. */
  saved: CapabilityBinding | null
  /** Provider presets served by the backend. */
  presets: readonly ModelProviderPreset[]
  errors: BindingErrors
  disabled?: boolean
  lockedKeyNote?: string
  onChange: (next: BindingDraft) => void
}

/** One capability binding: deployment mode, provider, protocol, endpoint and key, and model ID. */
export function CapabilityBindingEditor(props: CapabilityBindingEditorProps) {
  const { idPrefix, capability, draft, saved, presets, errors, disabled = false, lockedKeyNote, onChange } = props
  const preset = findPreset(presets, draft.provider_preset)
  const available = new Set(DEPLOYMENT_MODES.filter((mode) => presetsFor(presets, capability, mode).length > 0))
  return (
    <div className="space-y-5">
      <DeploymentModeCards name={`${idPrefix}-mode`} value={draft.deployment_mode} available={available} disabled={disabled} onChange={(mode) => onChange(applyMode(draft, mode, presets, capability))} />
      <ProviderChips presets={presetsFor(presets, capability, draft.deployment_mode)} value={draft.provider_preset} disabled={disabled} onSelect={(next) => onChange(applyPreset(draft, next, capability))} />
      {usesEndpoint(draft.backend) && (
        <EndpointFields idPrefix={idPrefix} capability={capability} draft={draft} saved={saved} preset={preset} errors={errors} disabled={disabled} lockedKeyNote={lockedKeyNote} onChange={onChange} />
      )}
      <div className="space-y-1">
        <label htmlFor={`${idPrefix}-model`} className="fs-label">Model ID</label>
        <input
          id={`${idPrefix}-model`} type="text" value={draft.model} disabled={disabled}
          onChange={(e) => onChange({ ...draft, model: e.target.value })}
          className="fs-input font-mono text-[12px]"
        />
      </div>
      {capability === "embedding" && (
        <NumericField
          id={`${idPrefix}-dimensions`} label="Dimensions" min={64} step={1} value={draft.dimensions} disabled={disabled} error={errors.dimensions}
          hint="Vector size the model returns; 64 to 4,096" onChange={(value) => onChange({ ...draft, dimensions: value })}
        />
      )}
    </div>
  )
}
