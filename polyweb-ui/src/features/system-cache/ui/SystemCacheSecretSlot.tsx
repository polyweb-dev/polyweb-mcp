import { Checkbox } from "@/shared/ui/Checkbox"
import { Tag } from "@/shared/ui/Tag"

/** Write-only encrypted vault API key slot with flex status header (zero overlap). */
export function SystemCacheSecretSlot(props: {
  id: string; label: string; configured: boolean; value: string; clear: boolean; disabled: boolean
  onChange: (value: string) => void; onClearChange: (clear: boolean) => void
}) {
  const { id, label, configured, value, clear, disabled, onChange, onClearChange } = props
  return (
    <div className="min-w-0 space-y-2">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <label htmlFor={id} className="fs-label !mb-0 min-w-0">{label}</label>
        {configured && <Tag tone={clear ? "warning" : "success"}>{clear ? "Will clear on save" : "Stored in vault"}</Tag>}
      </div>
      <input
        id={id} name={id} type="password" autoComplete="off" autoCapitalize="off" autoCorrect="off" spellCheck={false}
        data-1p-ignore data-lpignore="true" value={value} disabled={disabled || clear}
        placeholder={configured ? "Enter a new key to rotate" : "Optional API key"}
        onChange={(event) => onChange(event.target.value)}
        className="fs-input font-mono text-[12px]"
      />
      {configured && <Checkbox id={`${id}-clear`} checked={clear} disabled={disabled} onChange={onClearChange} label="Clear stored key on save" />}
    </div>
  )
}
