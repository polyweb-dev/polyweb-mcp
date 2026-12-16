import { Checkbox } from "@/shared/ui/Checkbox"
import { Tag } from "@/shared/ui/Tag"

export interface CacheSecretSlotProps {
  id: string; label: string; configured: boolean; value: string; clear: boolean; disabled: boolean; hint?: string
  /** Why the caller cannot write this key; shown instead of the hint, and the slot stays read-only. */
  lockedNote?: string
  onChange: (value: string) => void; onClearChange: (clear: boolean) => void
}

function slotPlaceholder(locked: boolean, configured: boolean): string {
  if (locked) return configured ? "Stored key in use" : "No key stored"
  return configured ? "Enter a new key to rotate" : "Optional API key"
}

function renderHeader({ id, label, configured, clear }: Pick<CacheSecretSlotProps, "id" | "label" | "configured" | "clear">, locked: boolean) {
  const clearing = clear && !locked
  return (
    <div className="mb-[6px] flex min-h-5 flex-wrap items-center justify-between gap-2">
      <label htmlFor={id} className="fs-label !mb-0 min-w-0 leading-5">{label}</label>
      {configured && <Tag tone={clearing ? "warning" : "success"}>{clearing ? "Will clear on save" : "Stored in vault"}</Tag>}
    </div>
  )
}

/** Write-only encrypted vault API key slot with flex status header (zero overlap). */
export function CacheSecretSlot(props: CacheSecretSlotProps) {
  const { id, configured, value, clear, disabled, hint, lockedNote, onChange, onClearChange } = props
  const locked = lockedNote !== undefined, note = lockedNote ?? hint
  return (
    <div className="min-w-0">
      {renderHeader(props, locked)}
      <input
        id={id} name={id} type="password" autoComplete="off" autoCapitalize="off" autoCorrect="off" spellCheck={false}
        data-1p-ignore data-lpignore="true" aria-describedby={note ? `${id}-hint` : undefined} value={locked ? "" : value} disabled={disabled || clear || locked}
        placeholder={slotPlaceholder(locked, configured)}
        onChange={(event) => onChange(event.target.value)}
        className="fs-input font-mono text-[12px]"
      />
      {note && <p id={`${id}-hint`} className="fs-hint">{note}</p>}
      {configured && !locked && <div className="mt-2"><Checkbox id={`${id}-clear`} checked={clear} disabled={disabled} onChange={onClearChange} label="Clear stored key on save" /></div>}
    </div>
  )
}
