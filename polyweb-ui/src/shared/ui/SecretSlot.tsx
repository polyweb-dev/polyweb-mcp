import { Checkbox } from "./Checkbox"
import { fieldDescribedBy } from "./fieldIds"
import { Tag } from "./Tag"

export interface SecretSlotProps {
  id: string
  label: string
  configured: boolean
  value: string
  clear: boolean
  disabled: boolean
  /** What the slot holds, for its placeholder and Clear checkbox: "key" (default), "password", "headers". */
  noun?: string
  hint?: string
  placeholder?: string
  /** Validation message; it replaces the hint and marks the slot invalid. */
  error?: string
  /** Why the caller cannot write this secret; shown instead of the hint, and the slot stays read-only. */
  lockedNote?: string
  /** Several lines, such as one `Header-Name: value` per line: a write-only text area instead of a masked input. */
  multiline?: boolean
  onChange: (value: string) => void
  onClearChange: (clear: boolean) => void
}

/** Never let the browser or a password manager remember, fix up, or fill a vault secret. */
const NO_AUTOFILL = {
  autoComplete: "off", autoCapitalize: "off", autoCorrect: "off", spellCheck: false, "data-1p-ignore": "true", "data-lpignore": "true",
} as const

function slotPlaceholder({ placeholder, noun = "key", configured }: SecretSlotProps, locked: boolean): string {
  if (locked) return configured ? `Stored ${noun} in use` : `No ${noun} stored`
  if (placeholder !== undefined) return placeholder
  return configured ? `Enter a new ${noun} to rotate` : `Optional ${noun === "key" ? "API key" : noun}`
}

function renderHeader({ id, label, configured, clear }: SecretSlotProps, locked: boolean) {
  const clearing = clear && !locked
  return (
    <div className="mb-[6px] flex min-h-5 flex-wrap items-center justify-between gap-2">
      <label htmlFor={id} className="fs-label !mb-0 min-w-0 leading-5">{label}</label>
      {configured && <Tag tone={clearing ? "warning" : "success"}>{clearing ? "Will clear on save" : "Stored in vault"}</Tag>}
    </div>
  )
}

function renderControl(props: SecretSlotProps, locked: boolean) {
  const { id, value, clear, disabled, error, multiline = false, onChange } = props
  const note = props.lockedNote ?? props.hint
  const shared = {
    ...NO_AUTOFILL, id, name: id, value: locked ? "" : value, disabled: disabled || clear || locked, placeholder: slotPlaceholder(props, locked),
    "aria-describedby": fieldDescribedBy(id, note, error), "aria-invalid": error ? true : undefined,
  }
  if (multiline) {
    return <textarea {...shared} rows={3} onChange={(event) => onChange(event.target.value)} className="fs-input h-auto resize-y py-1.5 font-mono text-[12px] leading-5" />
  }
  return <input {...shared} type="password" onChange={(event) => onChange(event.target.value)} className="fs-input font-mono text-[12px]" />
}

function renderNote({ id, hint, error, lockedNote }: SecretSlotProps) {
  if (error) return <p id={`${id}-error`} role="alert" className="fs-field-error">{error}</p>
  const note = lockedNote ?? hint
  return note ? <p id={`${id}-hint`} className="fs-hint">{note}</p> : null
}

/** Write-only vault slot: a stored secret is never shown, only rotated by typing or removed with Clear. */
export function SecretSlot(props: SecretSlotProps) {
  const { id, noun = "key", configured, clear, disabled, lockedNote, onClearChange } = props
  const locked = lockedNote !== undefined
  return (
    <div className="min-w-0">
      {renderHeader(props, locked)}
      {renderControl(props, locked)}
      {renderNote(props)}
      {configured && !locked && <div className="mt-2"><Checkbox id={`${id}-clear`} checked={clear} disabled={disabled} onChange={onClearChange} label={`Clear stored ${noun} on save`} /></div>}
    </div>
  )
}
