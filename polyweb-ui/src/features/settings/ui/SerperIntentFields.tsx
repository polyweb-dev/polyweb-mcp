import type { SerperIntentConfig } from "@/domains/settings"
import { Field } from "@/shared/ui/Field"
import { NumericField } from "@/shared/ui/NumericField"
import { Select } from "@/shared/ui/select"
import type { SelectOption } from "@/shared/ui/select"
import { TextField } from "@/shared/ui/TextField"
import {
  CUSTOM_PRESET_ID,
  SERPER_INTENT_PRESETS,
  inheritedBaseUrl,
  intentKeyHint,
  intentKeyStatus,
  matchPresetId,
} from "../model/serperIntentForm"
import type { IntentErrors, IntentForm } from "../model/serperIntentForm"
import { SerperIntentKeySlot } from "./SerperIntentKeySlot"

interface SerperIntentFieldsProps {
  config: SerperIntentConfig
  form: IntentForm
  errors: IntentErrors
  /** Read-only page or a save in flight. */
  disabled: boolean
  canManageKey: boolean
  onPatch: (next: Partial<IntentForm>) => void
  onPreset: (presetId: string) => void
}

function hostOf(url: string): string {
  return url.replace(/^https?:\/\//i, "")
}

const PRESET_OPTIONS: SelectOption[] = [
  ...SERPER_INTENT_PRESETS.map((preset) => ({ value: preset.id, label: preset.label, description: `${preset.model} on ${hostOf(preset.baseUrl)}` })),
  { value: CUSTOM_PRESET_ID, label: "Custom", description: "Your own endpoint and model" },
]

function renderPreset(props: SerperIntentFieldsProps) {
  const { config, form, disabled, onPreset } = props
  const presetId = matchPresetId(form, config)
  const label = PRESET_OPTIONS.find((option) => option.value === presetId)?.label ?? "Custom"
  return (
    <Field id="serper-intent-preset" label="Preset" hint="Fills the endpoint and model. Both stay editable">
      <Select
        id="serper-intent-preset" ariaLabel="Preset" ariaDescribedBy="serper-intent-preset-hint" value={presetId}
        options={PRESET_OPTIONS} disabled={disabled}
        renderValue={() => <span className="truncate">{label}</span>}
        onValueChange={onPreset}
      />
    </Field>
  )
}

function renderEndpoint(props: SerperIntentFieldsProps) {
  const { config, form, errors, disabled, onPatch } = props
  const inherited = inheritedBaseUrl(config)
  return (
    <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
      <TextField
        id="serper-intent-url" label="Endpoint URL" type="url" mono disabled={disabled} maxLength={2048}
        placeholder={inherited} value={form.baseUrl} error={errors.baseUrl ?? null}
        hint={`Leave empty to use ${hostOf(inherited)}`}
        onChange={(baseUrl) => onPatch({ baseUrl })}
      />
      <TextField
        id="serper-intent-model" label="Model ID" type="text" mono disabled={disabled} maxLength={128}
        placeholder="typesafe/jev-1.14" value={form.model} error={errors.model ?? null}
        hint="Separate from the cache classifier"
        onChange={(model) => onPatch({ model })}
      />
    </div>
  )
}

function renderThresholds(props: SerperIntentFieldsProps) {
  const { form, errors, disabled, onPatch } = props
  return (
    <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
      <NumericField
        id="serper-intent-confidence" label="Minimum confidence" min={0} step={0.05} disabled={disabled}
        value={form.minConfidence} error={errors.minConfidence} hint="0–1. Below it, the search stays on web"
        onChange={(minConfidence) => onPatch({ minConfidence })}
      />
      <NumericField
        id="serper-intent-timeout" label="Classifier timeout" min={100} step={50} disabled={disabled}
        value={form.timeoutMs} error={errors.timeoutMs} hint="100–5,000 ms. On timeout, the search stays on web"
        onChange={(timeoutMs) => onPatch({ timeoutMs })}
      />
    </div>
  )
}

/** Preset, endpoint, model, optional vault key and thresholds of the classifier. */
export function SerperIntentFields(props: SerperIntentFieldsProps) {
  const { config, form, errors, disabled, canManageKey, onPatch } = props
  return (
    <div className="space-y-5">
      <div className="max-w-md">{renderPreset(props)}</div>
      {renderEndpoint(props)}
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
        <SerperIntentKeySlot
          id="serper-intent-key" status={intentKeyStatus(form, config)} stored={config.apiKeyConfigured}
          value={form.apiKey} clear={form.clearKey} disabled={disabled} locked={!canManageKey}
          hint={intentKeyHint(form, config, canManageKey)} error={errors.apiKey}
          onChange={(apiKey) => onPatch({ apiKey })}
          onClearChange={(clearKey) => onPatch({ clearKey, apiKey: "" })}
        />
      </div>
      {renderThresholds(props)}
    </div>
  )
}
