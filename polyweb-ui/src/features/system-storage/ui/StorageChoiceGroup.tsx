import { cn } from "cn"
import { Tag } from "@/shared/ui/Tag"
import type { ChoiceOption } from "../model/storageCatalog"

interface StorageChoiceGroupProps<T extends string> {
  label: string
  name: string
  value: T
  options: readonly ChoiceOption<T>[]
  disabled: boolean
  onChange: (value: T) => void
  className?: string
}

/** Exclusive engine or destination picker as radio cards; a disabled card stays visible as roadmap. */
export function StorageChoiceGroup<T extends string>({ label, name, value, options, disabled, onChange, className }: StorageChoiceGroupProps<T>) {
  return (
    <fieldset className="min-w-0">
      <legend className="fs-label">{label}</legend>
      <div className={cn("grid grid-cols-1 gap-2 sm:grid-cols-2", className)}>
        {options.map((option) => {
          const selected = option.value === value, locked = disabled || option.disabled === true
          return (
            <label
              key={option.value}
              className={cn(
                "flex min-w-0 items-start gap-3 rounded-lg border px-3 py-2.5 transition-colors motion-reduce:transition-none has-[:focus-visible]:ring-2 has-[:focus-visible]:ring-[var(--signal)]/40",
                selected ? "border-[color-mix(in_srgb,var(--signal)_55%,transparent)] bg-[var(--raised)]" : "border-[var(--border-subtle)] bg-[var(--surface)]",
                locked ? "cursor-not-allowed" : "cursor-pointer hover:border-[var(--muted)]",
                option.disabled === true && "opacity-60",
              )}
            >
              <input type="radio" name={name} value={option.value} checked={selected} disabled={locked} onChange={() => onChange(option.value)} className="mt-1 accent-[var(--signal)]" />
              <span className="min-w-0 flex-1">
                <span className="flex flex-wrap items-center gap-2">
                  <span className="text-[13px] font-medium text-[var(--text-strong)]">{option.label}</span>
                  {option.badge !== undefined && <Tag tone={option.disabled === true ? "neutral" : "accent"}>{option.badge}</Tag>}
                </span>
                <span className="mt-0.5 block text-[12px] leading-4 text-[var(--muted)]">{option.description}</span>
              </span>
            </label>
          )
        })}
      </div>
    </fieldset>
  )
}
