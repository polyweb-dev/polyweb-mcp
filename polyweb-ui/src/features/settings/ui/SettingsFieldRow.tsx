import { useState } from "react"
import { cn } from "cn"
import { FIELD_SPECS, disabledOptionReason, fieldLabel, formatSettingsValue } from "@/domains/settings"
import type { SettingsField, SettingsValue } from "@/domains/settings"
import { controlValue, isInheritPending } from "../model/settingsDraft"
import type { SettingsDraft } from "../model/settingsDraft"
import type { NumericFloor } from "./NumberSettingControl"
import { SETTING_CONTROL_COLUMN } from "./settingControlStyles"
import { SettingsFieldControl } from "./SettingsFieldControl"
import { SettingsFieldHint } from "./SettingsFieldHint"

export const CONSTRAINT_NOTE = "Your override exceeds the system limit. The system limit applies"

interface SettingsFieldRowProps {
  field: SettingsField
  draft: SettingsDraft
  /** Caller holds `settings.write`. */
  editable: boolean
  pending: boolean
  /** Bumped after a save, discard or reload so number inputs restart from the value. */
  generation: number
  minFloor?: NumericFloor
  onChange: (field: SettingsField, value: SettingsValue) => void
  onInherit: (field: SettingsField) => void
  /** Whether the field's input holds a value the draft can take. */
  onValidity: (fieldId: string, valid: boolean) => void
}

function fieldHelp(field: SettingsField, draft: SettingsDraft): string | null {
  if (field.id === "trace.detail") {
    return "API keys, auth headers, cookies, passwords and tokens are always removed from traces"
  }
  if (field.id === "trace.retention_days") {
    return controlValue(draft, field) === null
      ? "Traces stay until you delete them"
      : "The system can delete traces after this limit"
  }
  return FIELD_SPECS[field.id]?.description ?? null
}

/** The trace fields carry their own help line instead of the override hint. */
const OWN_HELP_FIELDS: ReadonlySet<string> = new Set(["trace.retention_days", "trace.detail"])

const CACHE_TTL_FIELDS: ReadonlySet<string> = new Set([
  "execution.cache_ttl_seconds",
  "execution.fetch_cache_ttl_seconds",
  "execution.cache_ttl_dynamic_seconds",
  "execution.cache_ttl_evergreen_seconds",
])

const DURATION_UNITS: ReadonlyArray<readonly [number, string, string]> = [
  [86400, "day", "days"],
  [3600, "hr", "hr"],
  [60, "min", "min"],
]

function formatDurationSeconds(seconds: number): string {
  for (const [unit, singular, plural] of DURATION_UNITS) {
    if (seconds >= unit && seconds % unit === 0) {
      const count = seconds / unit
      return `${count} ${count === 1 ? singular : plural} (${seconds} s)`
    }
  }
  return `${seconds} s`
}

function readOnlyText(field: SettingsField): string {
  if (typeof field.effectiveValue === "number" && CACHE_TTL_FIELDS.has(field.id)) {
    return formatDurationSeconds(field.effectiveValue)
  }
  return formatSettingsValue(field.id, field.effectiveValue)
}

function readOnlyValueClass(fieldId: string): string {
  const control = FIELD_SPECS[fieldId]?.control
  const mono = control?.kind === "string" && control.mono === true
  return cn("flex h-8 items-center text-[var(--text)] tnum", mono && "font-mono text-[12px]")
}

function isLimitedTraceDetail(field: SettingsField): boolean {
  return field.id === "trace.detail" && disabledOptionReason(field, "full") !== null
}

function controlKey(generation: number, field: SettingsField, inheriting: boolean): string {
  return `${generation}:${String(field.effectiveValue)}:${inheriting ? "inherit" : "value"}`
}

/**
 * One settings field on one line: the label (and a quiet hint only when the
 * project overrides it) on the left, the control in a fixed-width column on
 * the right. An editor sees the control; a reader sees the value as text.
 */
export function SettingsFieldRow(props: SettingsFieldRowProps) {
  const { field, draft, editable, pending, generation, minFloor, onChange, onInherit, onValidity } = props
  const [resetCount, setResetCount] = useState(0)
  const canEdit = editable && field.overrideAllowed
  const inheriting = isInheritPending(draft, field)
  const limitedDetail = isLimitedTraceDetail(field)
  const help = fieldHelp(field, draft)
  const floorProps = minFloor === undefined ? {} : { minFloor }

  function handleReset(): void {
    setResetCount((count) => count + 1)
    onInherit(field)
  }

  return (
    <div
      data-testid={`settings-field-${field.id}`}
      className="flex items-start justify-between gap-8 px-4 py-3 text-[13px]"
    >
      <div className="min-w-0 space-y-1 pt-1">
        <p className="leading-5 font-medium text-[var(--text-strong)]">{fieldLabel(field.id)}</p>
        {help !== null && <p className="text-[12px] text-[var(--muted)]">{help}</p>}
        {limitedDetail && <p className="text-[12px] text-[var(--muted)]">The system limit is metadata only</p>}
        {!OWN_HELP_FIELDS.has(field.id) && <SettingsFieldHint
          field={field}
          inheriting={inheriting}
          canReset={canEdit}
          pending={pending}
          onReset={handleReset}
        />}
        {field.constraintApplied && <p className="text-[12px] leading-4 text-[var(--status-warning)]">{CONSTRAINT_NOTE}</p>}
      </div>
      <div className={SETTING_CONTROL_COLUMN}>
        {canEdit && !limitedDetail ? (
          <SettingsFieldControl
            key={`${controlKey(generation, field, inheriting)}:${resetCount}`}
            field={field}
            value={controlValue(draft, field)}
            disabled={pending}
            {...floorProps}
            onChange={(value) => onChange(field, value)}
            onValidity={(valid) => onValidity(field.id, valid)}
          />
        ) : (
          <p className={readOnlyValueClass(field.id)}>{readOnlyText(field)}</p>
        )}
      </div>
    </div>
  )
}
