import { Building2, Cpu, KeyRound, Server, type LucideIcon } from "lucide-react"
import { cn } from "cn"
import { Tag } from "@/shared/ui/Tag"
import { DEPLOYMENT_MODE_COPY } from "../model/modelFormat"
import { DEPLOYMENT_MODES, type DeploymentMode } from "../model/modelsTypes"

const MODE_ICONS: Record<DeploymentMode, LucideIcon> = { cloud: KeyRound, local: Cpu, self_hosted: Server, custom: Building2 }

export interface DeploymentModeCardsProps {
  name: string
  value: DeploymentMode
  /** Modes that offer at least one provider for the capability; the rest stay visible but disabled. */
  available: ReadonlySet<DeploymentMode>
  disabled?: boolean
  onChange: (mode: DeploymentMode) => void
}

/** Where the model runs, as one radio list: hosted with your key, on this machine, on your network, or a custom endpoint. */
export function DeploymentModeCards({ name, value, available, disabled = false, onChange }: DeploymentModeCardsProps) {
  return (
    <div role="radiogroup" aria-label="Deployment mode" className="overflow-hidden rounded-lg border border-[var(--border-subtle)] divide-y divide-[var(--hairline)]">
      {DEPLOYMENT_MODES.map((mode) => {
        const Icon = MODE_ICONS[mode], copy = DEPLOYMENT_MODE_COPY[mode], selected = mode === value, off = disabled || !available.has(mode)
        return (
          <label
            key={mode}
            className={cn(
              "flex items-center gap-3 px-4 py-3 transition-colors motion-reduce:transition-none has-[:focus-visible]:bg-[var(--elevated)] has-[:focus-visible]:ring-2 has-[:focus-visible]:ring-inset has-[:focus-visible]:ring-[var(--signal)]/60",
              selected ? "bg-[color-mix(in_srgb,var(--signal)_7%,transparent)]" : "hover:bg-[var(--elevated)]",
              off ? "cursor-not-allowed opacity-50" : "cursor-pointer"
            )}
          >
            <input type="radio" name={name} value={mode} checked={selected} disabled={off} onChange={() => onChange(mode)} className="sr-only" />
            <span aria-hidden="true" className="grid size-8 shrink-0 place-items-center rounded-md border border-[var(--border-subtle)] bg-[var(--surface)] text-[var(--muted)]">
              <Icon className="size-4" strokeWidth={1.75} />
            </span>
            <span className="min-w-0 flex-1">
              <span className="flex items-center gap-2 text-[13px] font-medium text-[var(--text-strong)]">
                {copy.label}
                {selected && <span aria-hidden="true"><Tag tone="accent">Active</Tag></span>}
              </span>
              <span className="block text-[12px] text-[var(--muted)]">{available.has(mode) ? copy.description : "No providers for this capability"}</span>
            </span>
            <span aria-hidden="true" className={cn("grid size-4 shrink-0 place-items-center rounded-full border", selected ? "border-[var(--signal)]" : "border-[var(--border-subtle)]")}>
              {selected && <span className="size-2 rounded-full bg-[var(--signal)]" />}
            </span>
          </label>
        )
      })}
    </div>
  )
}
