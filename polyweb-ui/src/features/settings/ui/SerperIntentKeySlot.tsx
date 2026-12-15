import { Checkbox } from "@/shared/ui/Checkbox"
import { Tag } from "@/shared/ui/Tag"
import type { KeyStatus } from "../model/serperIntentForm"

interface SerperIntentKeySlotProps {
  id: string
  status: KeyStatus
  /** A project key is stored, so it can be cleared. */
  stored: boolean
  value: string
  clear: boolean
  /** Locks the whole slot (read-only page or a save in flight). */
  disabled: boolean
  /** Locks only the key controls (no `credentials.manage_private`). */
  locked: boolean
  hint: string
  error: string | undefined
  onChange: (value: string) => void
  onClearChange: (clear: boolean) => void
}

/** Write-only, encrypted vault key: a status tag, a never-prefilled input and an optional clear. */
export function SerperIntentKeySlot(props: SerperIntentKeySlotProps) {
  const { id, status, stored, value, clear, disabled, locked, hint, error, onChange, onClearChange } = props
  const describedBy = error ? `${id}-error` : `${id}-hint`
  return (
    <div className="min-w-0">
      <div className="mb-[6px] flex min-h-5 flex-wrap items-center justify-between gap-2">
        <label htmlFor={id} className="fs-label !mb-0 min-w-0 leading-5">API key <span className="font-normal text-[var(--muted)]">(optional)</span></label>
        {status !== null && <Tag tone={status.tone}>{status.label}</Tag>}
      </div>
      <input
        id={id} name={id} type="password" autoComplete="off" autoCapitalize="off" autoCorrect="off" spellCheck={false}
        data-1p-ignore data-lpignore="true" value={value} disabled={disabled || locked || clear}
        placeholder={stored ? "Enter a new key to rotate" : "Paste a key, or leave empty"}
        aria-invalid={error ? true : undefined} aria-describedby={describedBy}
        onChange={(event) => onChange(event.target.value)}
        className="fs-input font-mono text-[12px]"
      />
      {error ? <p id={`${id}-error`} role="alert" className="fs-field-error">{error}</p> : <p id={`${id}-hint`} className="fs-hint">{hint}</p>}
      {stored && (
        <div className="mt-2">
          <Checkbox id={`${id}-clear`} checked={clear} disabled={disabled || locked} onChange={onClearChange} label="Clear stored key on save" />
        </div>
      )}
    </div>
  )
}
