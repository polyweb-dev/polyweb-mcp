import { Info } from "lucide-react"
import type { TraceDetail, TraceError } from "@/domains/activity"
import { cacheOnlyMissCopy } from "@/shared/lib/cacheProvenance"
import { formatTraceErrorDisplay } from "../model/traceRowPresentation"

/** Plain-language failure callout; raw codes stay in Technical identifiers. */
export function TraceDetailError({ trace, error, compact }: { trace: TraceDetail; error?: TraceError | null; compact?: boolean }) {
  const err = error === undefined ? trace.error : error
  if (err === null) return null
  if (err.type === "cache_only_miss") {
    const bypass = trace.cacheBypassReason ?? (trace.cacheHitTier === "bypass" ? "cache_bypass" : undefined)
    const copy = cacheOnlyMissCopy(bypass)
    return (
      <div role={compact ? undefined : "status"} className="flex flex-col gap-1 rounded-md border border-[var(--status-warning)]/35 bg-[var(--status-warning-wash)] px-3 py-2.5 text-[13px]">
        <div className="flex items-center gap-2 font-medium text-[var(--status-warning)]">
          <Info aria-hidden="true" className="size-4 shrink-0" />
          <span>{copy.title}</span>
        </div>
        <p className="m-0 text-[12px] leading-5 text-[var(--text)]">{copy.body}</p>
      </div>
    )
  }
  const display = formatTraceErrorDisplay(err)
  if (compact) {
    return (
      <div className="flex min-w-0 flex-col gap-0.5 text-[12px]">
        <span className="min-w-0 [overflow-wrap:anywhere]" style={{ color: "var(--status-danger)" }}>{display.message}</span>
        {display.hint !== null && <span className="min-w-0 text-[var(--muted)]">{display.hint}</span>}
      </div>
    )
  }
  return (
    <div
      role="alert"
      className="flex min-w-0 flex-col gap-1 rounded-md border p-3 text-[13px]"
      style={{
        borderColor: "color-mix(in srgb, var(--status-danger) 45%, transparent)",
        background: "var(--elevated)",
      }}
    >
      <span className="min-w-0 font-medium [overflow-wrap:anywhere]" style={{ color: "var(--status-danger)" }}>
        {display.message}
      </span>
      {display.hint !== null && <span className="min-w-0 text-[12px] leading-5 text-[var(--text)]">{display.hint}</span>}
    </div>
  )
}
