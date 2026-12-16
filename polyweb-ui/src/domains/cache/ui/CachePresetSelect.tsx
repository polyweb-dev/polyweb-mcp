import { Field } from "@/shared/ui/Field"
import { Select, type SelectOption } from "@/shared/ui/select"
import type { CachePreset } from "../model/cacheModelCatalog"

const CUSTOM = "custom"

export interface CachePresetSelectProps<TPatch> {
  id: string
  label: string
  presets: readonly CachePreset<TPatch>[]
  /** The preset the current values match, derived by the caller; null shows Custom. */
  activePresetId: string | null
  disabled?: boolean
  hint?: string
  /** Shown instead of Custom when nothing matches because the section is off, e.g. "Choose a preset". */
  emptyLabel?: string
  onApply: (preset: CachePreset<TPatch>) => void
}

function presetRow(option: SelectOption) {
  return (
    <span className="flex min-w-0 flex-col">
      <span className="truncate">{option.label}</span>
      <span className="truncate font-mono text-[11px] leading-4 text-[var(--muted)]">{option.description}</span>
    </span>
  )
}

/** Optional template picker: applying a preset fills fields once, and any later edit reads as Custom. */
export function CachePresetSelect<TPatch>({ id, label, presets, activePresetId, disabled, hint, emptyLabel, onApply }: CachePresetSelectProps<TPatch>) {
  const options = presets.map((p): SelectOption => ({ value: p.id, label: p.label, description: p.description }))
  const active = presets.find((p) => p.id === activePresetId)
  return (
    <Field id={id} label={label} hint={hint}>
      <Select
        id={id} ariaLabel={label} ariaDescribedBy={hint ? `${id}-hint` : undefined} align="end" value={active?.id ?? CUSTOM}
        options={options} disabled={disabled} renderOption={presetRow}
        renderValue={() => <span className={active || !emptyLabel ? "truncate" : "truncate text-[var(--muted)]"}>{active?.label ?? emptyLabel ?? "Custom"}</span>}
        onValueChange={(next) => { const preset = presets.find((p) => p.id === next); if (preset) onApply(preset) }}
      />
    </Field>
  )
}
