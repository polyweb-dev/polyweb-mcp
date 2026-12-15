import { FIELD_SPECS, numericMax } from "@/domains/settings"
import type { FieldControl, SettingsField, SettingsValue } from "@/domains/settings"
import { Switch } from "@/shared/ui/Switch"
import { EnumSettingControl } from "./EnumSettingControl"
import { NumberSettingControl } from "./NumberSettingControl"
import type { NumericFloor } from "./NumberSettingControl"
import { StringSettingControl } from "./StringSettingControl"

interface SettingsFieldControlProps {
  field: SettingsField
  value: SettingsValue
  disabled: boolean
  minFloor?: NumericFloor
  onChange: (value: SettingsValue) => void
  /** Number and string inputs report whether they hold a value the draft can take. */
  onValidity: (valid: boolean) => void
}

interface RetentionControlProps {
  id: string
  field: SettingsField
  control: Extract<FieldControl, { kind: "number" }>
  value: SettingsValue
  disabled: boolean
  onChange: (value: SettingsValue) => void
  onValidity: (valid: boolean) => void
}

function renderRetentionDaysControl({
  id,
  field,
  control,
  value,
  disabled,
  onChange,
  onValidity,
}: RetentionControlProps) {
  const max = numericMax(field, control.max)
  return (
    <div className="flex flex-wrap items-center gap-2">
      <Switch
        label="Delete old traces"
        checked={typeof value === "number"}
        disabled={disabled}
        onChange={(checked) => onChange(checked ? Math.min(30, max) : null)}
      />
      {typeof value === "number" && (
        <div className="flex items-center gap-2">
          <span className="text-[var(--muted)]">after</span>
          <div className="w-20">
            <NumberSettingControl
              id={id}
              label="Days"
              value={value}
              bounds={{ ...control, max }}
              suffix="days"
              disabled={disabled}
              onChange={onChange}
              onValidity={onValidity}
            />
          </div>
        </div>
      )}
    </div>
  )
}

/** Edit one field by its catalog control kind. */
export function SettingsFieldControl({ field, value, disabled, minFloor, onChange, onValidity }: SettingsFieldControlProps) {
  const spec = FIELD_SPECS[field.id]
  if (spec === undefined) return null
  const { control, label } = spec
  const id = `setting-${field.id}`

  if (control.kind === "boolean") {
    return (
      <div className="flex h-8 items-center">
        <Switch id={id} ariaLabel={label} checked={value === true} disabled={disabled} onChange={onChange} />
      </div>
    )
  }
  if (control.kind === "enum") {
    return (
      <EnumSettingControl
        id={id}
        label={label}
        field={field}
        options={control.options}
        value={typeof value === "string" ? value : ""}
        disabled={disabled}
        onChange={onChange}
      />
    )
  }
  if (control.kind === "string") {
    return (
      <StringSettingControl
        id={id}
        label={label}
        value={typeof value === "string" ? value : ""}
        bounds={{ minLength: control.minLength, maxLength: control.maxLength }}
        presets={control.presets}
        placeholder={control.placeholder}
        mono={control.mono}
        disabled={disabled}
        onChange={onChange}
        onValidity={onValidity}
      />
    )
  }
  if (field.id === "trace.retention_days") {
    return renderRetentionDaysControl({ id, field, control, value, disabled, onChange, onValidity })
  }
  return (
    <NumberSettingControl
      id={id}
      label={label}
      value={typeof value === "number" ? value : null}
      bounds={{ ...control, max: numericMax(field, control.max) }}
      {...(minFloor === undefined ? {} : { minFloor })}
      suffix={control.suffix}
      disabled={disabled}
      onChange={onChange}
      onValidity={onValidity}
    />
  )
}
