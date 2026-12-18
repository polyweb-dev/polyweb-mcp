import { Checkbox } from "@/shared/ui/Checkbox"
import { Tag } from "@/shared/ui/Tag"

interface StorageSecretSlotProps {
  id: string
  label: string
  /** What the slot holds, for the clear checkbox: "key", "password", "headers". */
  noun: string
  configured: boolean
  value: string
  clear: boolean
  disabled: boolean
  hint?: string
  placeholder?: string
  onChange: (value: string) => void
  onClearChange: (clear: boolean) => void
}

const defaultPlaceholder = (noun: string, configured: boolean): string => (configured ? `Enter a new ${noun} to rotate` : `Optional ${noun}`)

/** Write-only vault slot: a stored secret is never shown, only rotated by typing or removed with Clear. */
export function StorageSecretSlot({ id, label, noun, configured, value, clear, disabled, hint, placeholder, onChange, onClearChange }: StorageSecretSlotProps) {
  return (
    <div className="min-w-0">
      <div className="mb-[6px] flex min-h-5 flex-wrap items-center justify-between gap-2">
        <label htmlFor={id} className="fs-label !mb-0 min-w-0 leading-5">{label}</label>
        {configured && <Tag tone={clear ? "warning" : "success"}>{clear ? "Will clear on save" : "Stored in vault"}</Tag>}
      </div>
      <input
        id={id} name={id} type="password" autoComplete="off" autoCapitalize="off" autoCorrect="off" spellCheck={false}
        data-1p-ignore data-lpignore="true" aria-describedby={hint ? `${id}-hint` : undefined} value={value} disabled={disabled || clear}
        placeholder={placeholder ?? defaultPlaceholder(noun, configured)}
        onChange={(event) => onChange(event.target.value)} className="fs-input font-mono text-[12px]"
      />
      {hint && <p id={`${id}-hint`} className="fs-hint">{hint}</p>}
      {configured && <div className="mt-2"><Checkbox id={`${id}-clear`} checked={clear} disabled={disabled} onChange={onClearChange} label={`Clear stored ${noun} on save`} /></div>}
    </div>
  )
}
