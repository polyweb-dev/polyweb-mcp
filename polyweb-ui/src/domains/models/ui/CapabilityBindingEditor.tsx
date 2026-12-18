import { NumericField } from "@/shared/ui/NumericField"
import {
  applyMode, applyPreset, findPreset, presetsFor, resetToPreset, usesEndpoint, withModel, type BindingDraft, type BindingErrors,
} from "../model/bindingDraft"
import { DEPLOYMENT_MODES, type ActiveCapability, type CapabilityBinding, type ModelProviderPreset } from "../model/modelsTypes"
import { useModelDiscovery } from "../model/useModelDiscovery"
import { DeploymentModeCards } from "./DeploymentModeCards"
import { EndpointFields } from "./EndpointFields"
import { ModelPicker } from "./ModelPicker"
import { ProviderChips } from "./ProviderChips"

export interface CapabilityBindingEditorProps {
  idPrefix: string
  capability: ActiveCapability
  draft: BindingDraft
  /** The saved binding, whose stored key the draft may keep; null for a new override. */
  saved: CapabilityBinding | null
  /** Provider presets served by the backend. */
  presets: readonly ModelProviderPreset[]
  errors: BindingErrors
  disabled?: boolean
  /** Discovery and probes run in this project's scope when set. */
  projectId?: string | null
  lockedKeyNote?: string
  onChange: (next: BindingDraft) => void
}

/** One capability binding: deployment mode, provider, protocol, endpoint and key, and a live model picker. Shared by system and project screens. */
export function CapabilityBindingEditor(props: CapabilityBindingEditorProps) {
  const { idPrefix, capability, draft, saved, presets, errors, disabled = false, projectId = null, lockedKeyNote, onChange } = props
  const preset = findPreset(presets, draft.provider_preset)
  const discovery = useModelDiscovery({ capability, draft, preset, projectId })
  const available = new Set(DEPLOYMENT_MODES.filter((mode) => presetsFor(presets, capability, mode).length > 0))
  return (
    <div className="space-y-5">
      <DeploymentModeCards name={`${idPrefix}-mode`} value={draft.deployment_mode} available={available} disabled={disabled} onChange={(mode) => onChange(applyMode(draft, mode, presets, capability))} />
      <ProviderChips presets={presetsFor(presets, capability, draft.deployment_mode)} value={draft.provider_preset} disabled={disabled} onSelect={(next) => onChange(applyPreset(draft, next, capability))} />
      {usesEndpoint(draft.backend) && (
        <EndpointFields idPrefix={idPrefix} capability={capability} draft={draft} saved={saved} preset={preset} errors={errors} disabled={disabled} lockedKeyNote={lockedKeyNote} onChange={onChange} />
      )}
      <ModelPicker
        idPrefix={idPrefix} discovery={discovery} value={draft.model} disabled={disabled}
        onSelect={(modelId, model) => onChange(withModel(draft, capability, modelId, model?.dimensions ?? null))} onReset={() => onChange(resetToPreset(draft, preset, capability))}
      />
      {capability === "embedding" && (
        <NumericField
          id={`${idPrefix}-dimensions`} label="Dimensions" min={64} step={1} value={draft.dimensions} disabled={disabled} error={errors.dimensions}
          hint="Vector size the model returns; 64 to 4,096" onChange={(value) => onChange({ ...draft, dimensions: value })}
        />
      )}
    </div>
  )
}
