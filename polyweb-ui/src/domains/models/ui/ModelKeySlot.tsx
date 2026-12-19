import { AlertTriangle, CheckCircle2, ExternalLink } from "lucide-react"
import { Checkbox } from "@/shared/ui/Checkbox"
import { Tag } from "@/shared/ui/Tag"
import type { CapabilityBinding, ModelProviderPreset } from "../model/modelsTypes"

export interface ModelKeySlotProps {
  id: string
  /** The saved binding the stored key belongs to, if any. */
  saved: CapabilityBinding | null
  preset: ModelProviderPreset | null
  value: string
  clear: boolean
  /** Saving the draft's endpoint would drop the stored key (it is bound to the old origin). */
  willDropStored: boolean
  disabled?: boolean
  /** Why the caller cannot write this key; shown instead of the hint, and the slot stays read-only. */
  lockedNote?: string
  onChange: (value: string) => void
  onClearChange: (clear: boolean) => void
}

const optionalKey = (preset: ModelProviderPreset | null): boolean => preset === null || !preset.requires_api_key

function slotHint(preset: ModelProviderPreset | null): string {
  if (optionalKey(preset)) return "Optional. Sent as a bearer token; leave empty for an endpoint without auth"
  return "Stored encrypted in the vault and never shown again"
}

function placeholderFor(stored: boolean, locked: boolean): string {
  if (locked) return stored ? "Stored key in use" : "No key stored"
  return stored ? "Paste a new key to rotate" : "Paste your API key"
}

function renderStoredBadge(saved: CapabilityBinding, clearing: boolean, willDrop: boolean) {
  if (clearing || willDrop) return <Tag tone="warning">Will clear on save</Tag>
  return (
    <span className="inline-flex items-center gap-1.5 text-[12px] text-[var(--muted)]">
      <Tag tone="success">Stored in vault</Tag>
      {saved.api_key_hint && <span className="font-mono">{saved.api_key_hint}</span>}
      <CheckCircle2 aria-hidden="true" className="size-3.5 text-[var(--status-healthy)]" />
    </span>
  )
}

function renderHeader(props: ModelKeySlotProps, locked: boolean) {
  const { id, saved, preset, clear, willDropStored } = props
  const safeKeyUrl = preset?.api_key_url && /^https?:\/\//i.test(preset.api_key_url) ? preset.api_key_url : null
  return (
    <div className="mb-[6px] flex min-h-5 flex-wrap items-center justify-between gap-2">
      <label htmlFor={id} className="fs-label !mb-0 leading-5">{optionalKey(preset) ? "API key (optional)" : "API key"}</label>
      <span className="flex flex-wrap items-center gap-3">
        {saved?.api_key_configured && renderStoredBadge(saved, clear && !locked, willDropStored && !locked)}
        {safeKeyUrl && (
          <a href={safeKeyUrl} target="_blank" rel="noopener noreferrer" className="inline-flex items-center gap-1 text-[12px] text-[var(--signal-ink)] hover:underline">
            Get your API key<ExternalLink aria-hidden="true" className="size-3" />
          </a>
        )}
      </span>
    </div>
  )
}

function renderFooter(props: ModelKeySlotProps, stored: boolean) {
  const { id, clear, willDropStored, disabled = false, onClearChange } = props
  return (
    <>
      {willDropStored && (
        <p role="status" className="mt-2 flex items-start gap-2 text-[12px] text-[var(--status-warning)]">
          <AlertTriangle aria-hidden="true" className="mt-0.5 size-3.5 shrink-0" />
          <span>The stored key belongs to the previous endpoint and is removed when you save. Paste a key for the new endpoint</span>
        </p>
      )}
      {stored && <div className="mt-2"><Checkbox id={`${id}-clear`} checked={clear} disabled={disabled} onChange={onClearChange} label="Clear stored key on save" /></div>}
    </>
  )
}

/** Write-only vault key slot: stored-key status, provider key link, rotation, clearing, and an origin-change warning. */
export function ModelKeySlot(props: ModelKeySlotProps) {
  const { id, saved, preset, value, clear, disabled = false, lockedNote, onChange } = props
  const stored = saved?.api_key_configured === true, locked = lockedNote !== undefined
  return (
    <div className="min-w-0">
      {renderHeader(props, locked)}
      <input
        id={id} name={id} type="password" autoComplete="off" autoCapitalize="off" autoCorrect="off" spellCheck={false} data-1p-ignore data-lpignore="true"
        aria-describedby={`${id}-hint`} value={locked ? "" : value} disabled={disabled || clear || locked} placeholder={placeholderFor(stored, locked)}
        onChange={(event) => onChange(event.target.value)} className="fs-input font-mono text-[12px]"
      />
      <p id={`${id}-hint`} className="fs-hint">{lockedNote ?? slotHint(preset)}</p>
      {!locked && renderFooter(props, stored)}
    </div>
  )
}
