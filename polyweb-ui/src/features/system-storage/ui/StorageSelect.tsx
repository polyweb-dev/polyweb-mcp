import { Field } from "@/shared/ui/Field"
import { Select, type SelectOption } from "@/shared/ui/select"

interface StorageSelectProps<T extends string> {
  id: string
  label: string
  value: T
  options: SelectOption[]
  allowed: readonly T[]
  disabled: boolean
  onChange: (value: T) => void
}

/** Labeled single choice from a closed set; an unknown value from the list is ignored. */
export function StorageSelect<T extends string>({ id, label, value, options, allowed, disabled, onChange }: StorageSelectProps<T>) {
  return (
    <Field id={id} label={label}>
      <Select
        id={id} ariaLabel={label} align="end" value={value} options={options} disabled={disabled}
        renderValue={(selected) => <span className="truncate">{options.find((o) => o.value === selected)?.label ?? selected}</span>}
        onValueChange={(next) => { const picked = allowed.find((item) => item === next); if (picked !== undefined) onChange(picked) }}
      />
    </Field>
  )
}
