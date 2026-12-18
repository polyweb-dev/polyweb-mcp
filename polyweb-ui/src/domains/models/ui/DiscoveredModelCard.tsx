import { cn } from "cn"
import { Tag } from "@/shared/ui/Tag"
import { modelFacts } from "../model/modelFormat"
import type { DiscoveredModel } from "../model/modelsTypes"

export interface DiscoveredModelCardProps {
  name: string
  model: DiscoveredModel
  selected: boolean
  disabled?: boolean
  onSelect: (model: DiscoveredModel) => void
}

/** One selectable catalog row: display name, model id, and the metadata the provider reports. */
export function DiscoveredModelCard({ name, model, selected, disabled = false, onSelect }: DiscoveredModelCardProps) {
  const detail = [...modelFacts(model), model.description].filter(Boolean).join(", "), showId = model.name !== model.id
  return (
    <label
      className={cn(
        "flex min-w-0 items-center gap-3 rounded-md border px-3 py-2 transition-colors motion-reduce:transition-none has-[:focus-visible]:ring-2 has-[:focus-visible]:ring-[var(--signal)]/40",
        selected ? "border-[color-mix(in_srgb,var(--signal)_55%,transparent)] bg-[color-mix(in_srgb,var(--signal)_7%,transparent)]" : "border-[var(--border-subtle)] hover:bg-[var(--elevated)]",
        disabled ? "cursor-not-allowed opacity-60" : "cursor-pointer"
      )}
    >
      <input type="radio" name={name} value={model.id} checked={selected} disabled={disabled} onChange={() => onSelect(model)} className="sr-only" />
      <span aria-hidden="true" className={cn("size-1.5 shrink-0 rounded-full", selected ? "bg-[var(--signal)]" : "bg-[var(--muted)]/50")} />
      <span className="min-w-0 flex-1">
        <span className="flex min-w-0 flex-wrap items-baseline gap-x-2">
          <span className="truncate text-[13px] font-medium text-[var(--text-strong)]">{model.name}</span>
          {showId && <span className="truncate font-mono text-[11px] text-[var(--muted)]">{model.id}</span>}
        </span>
        {detail && <span className="block truncate text-[12px] text-[var(--muted)]">{detail}</span>}
      </span>
      {selected && <Tag tone="accent">Active</Tag>}
    </label>
  )
}
