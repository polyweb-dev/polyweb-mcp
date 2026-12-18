import { AlertTriangle } from "lucide-react"
import type { ReactNode } from "react"

/** Inline warning inside a panel, such as a pending restart before a change takes effect. */
export function InlineNotice({ children }: { children: ReactNode }) {
  return (
    <div role="status" className="flex items-start gap-2 rounded-md border border-[color-mix(in_srgb,var(--status-warning)_40%,transparent)] bg-[var(--surface)] px-3 py-2 text-[12px] text-[var(--status-warning)]">
      <AlertTriangle className="mt-0.5 size-4 shrink-0" aria-hidden="true" />
      <span>{children}</span>
    </div>
  )
}
