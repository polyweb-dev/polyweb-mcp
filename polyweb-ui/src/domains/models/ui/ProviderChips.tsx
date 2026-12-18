import { Check } from "lucide-react"
import { cn } from "cn"
import { ProviderLogo } from "@/shared/ui/ProviderLogo"
import type { ModelProviderPreset } from "../model/modelsTypes"

export interface ProviderChipsProps {
  presets: readonly ModelProviderPreset[]
  value: string
  disabled?: boolean
  onSelect: (preset: ModelProviderPreset) => void
}

/** Provider pills for the active capability and mode; picking one prefills its protocol and endpoint. */
export function ProviderChips({ presets, value, disabled = false, onSelect }: ProviderChipsProps) {
  if (presets.length === 0) return null
  return (
    <div role="group" aria-label="Provider" className="flex flex-wrap gap-2">
      {presets.map((preset) => {
        const selected = preset.id === value
        return (
          <button
            key={preset.id}
            type="button"
            aria-pressed={selected}
            disabled={disabled}
            onClick={() => onSelect(preset)}
            className={cn(
              "inline-flex h-8 items-center gap-2 rounded-full border px-3 text-[13px] transition-colors motion-reduce:transition-none",
              "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--signal)]/40 disabled:cursor-not-allowed disabled:opacity-50",
              selected
                ? "border-[color-mix(in_srgb,var(--signal)_55%,transparent)] bg-[color-mix(in_srgb,var(--signal)_10%,transparent)] font-medium text-[var(--text-strong)]"
                : "border-[var(--border-subtle)] text-[var(--text)] hover:border-[var(--muted)] hover:text-[var(--text-strong)]"
            )}
          >
            <ProviderLogo providerId={preset.id} name={preset.label} />
            <span>{preset.label}</span>
            {preset.supports_keyless && <span className="text-[11px] text-[var(--muted)]">Keyless</span>}
            {selected && <Check aria-hidden="true" className="size-3.5 text-[var(--signal-ink)]" strokeWidth={2.5} />}
          </button>
        )
      })}
    </div>
  )
}
