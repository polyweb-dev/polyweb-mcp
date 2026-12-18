import type { ReactNode } from "react"
import { cn } from "cn"
import { ACTIVE_CAPABILITIES, CAPABILITY_COPY, isBindingActive, type ActiveCapability, type BindingDraft } from "@/domains/models"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/shared/ui/tabs"

export interface CapabilityTabsProps {
  value: ActiveCapability
  drafts: Record<ActiveCapability, BindingDraft>
  onChange: (capability: ActiveCapability) => void
  children: ReactNode
}

const pick = (value: unknown): ActiveCapability | null => ACTIVE_CAPABILITIES.find((cap) => cap === value) ?? null

/** Pill tabs across the capabilities, each with a live on/off dot, and the active capability's panel. */
export function CapabilityTabs({ value, drafts, onChange, children }: CapabilityTabsProps) {
  return (
    <Tabs value={value} onValueChange={(next) => { const cap = pick(next); if (cap) onChange(cap) }}>
      <TabsList variant="pill" aria-label="Model capabilities" className="h-9">
        {ACTIVE_CAPABILITIES.map((cap) => {
          const on = isBindingActive(drafts[cap])
          return (
            <TabsTrigger key={cap} value={cap} id={`models-tab-${cap}`} aria-controls={`models-panel-${cap}`} className="gap-2">
              <span aria-hidden="true" className={cn("size-1.5 rounded-full", on ? "bg-[var(--status-healthy)]" : "bg-[var(--muted)]/60")} />
              {CAPABILITY_COPY[cap].label}
              <span className="sr-only">{on ? ", on" : ", off"}</span>
            </TabsTrigger>
          )
        })}
      </TabsList>
      <TabsContent value={value} id={`models-panel-${value}`} aria-labelledby={`models-tab-${value}`} className="pt-2 text-[13px]">
        {children}
      </TabsContent>
    </Tabs>
  )
}
