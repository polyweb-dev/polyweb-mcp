import { SecretInput } from "@/shared/ui/SecretInput"
import { Tag } from "@/shared/ui/Tag"

export interface SystemCacheSecretSlotProps {
  id: string
  label: string
  configured: boolean
  value: string
  clear: boolean
  disabled: boolean
  onChange: (value: string) => void
  onClearChange: (clear: boolean) => void
}

/**
 * Write-only vault API key slot for Qdrant, embedding, reranker, or SystemOne
 * endpoints. Never reveals existing keys; lets admins rotate or clear them.
 */
export function SystemCacheSecretSlot({
  id,
  label,
  configured,
  value,
  clear,
  disabled,
  onChange,
  onClearChange,
}: SystemCacheSecretSlotProps) {
  return (
    <div className="space-y-1.5">
      <div className="relative">
        <SecretInput
          id={id}
          label={label}
          value={value}
          disabled={disabled || clear}
          placeholder={configured ? "Enter a new key to rotate…" : "Optional API key"}
          onChange={onChange}
        />
        {configured && (
          <div className="absolute right-0 top-0">
            <Tag tone={clear ? "warning" : "success"}>
              {clear ? "Will clear on save" : "Stored in vault"}
            </Tag>
          </div>
        )}
      </div>
      {configured && !disabled && (
        <label className="inline-flex cursor-pointer items-center gap-2 text-[12px] text-[var(--muted)]">
          <input
            type="checkbox"
            checked={clear}
            onChange={(event) => {
              onClearChange(event.target.checked)
              if (event.target.checked) onChange("")
            }}
            className="accent-[var(--signal)]"
          />
          Clear stored key on save
        </label>
      )}
    </div>
  )
}
