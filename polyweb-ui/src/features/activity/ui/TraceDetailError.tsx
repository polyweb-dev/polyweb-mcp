import { Info } from "lucide-react"
import type { TraceDetail, TraceError } from "@/domains/activity"
import { cacheOnlyMissCopy } from "@/shared/lib/cacheProvenance"
import { Tag } from "@/shared/ui/Tag"
import { formatTraceErrorDisplay } from "../model/traceRowPresentation"

function codeBadge(code: string | null) {
  if (code === null) return null
  return (
    <Tag tone="danger" className="mono text-[11px]">
      <code>{code}</code>
    </Tag>
  )
}

/** Plain-language failure callout with stable error code (never raw exception names). */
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
      <div className="flex min-w-0 flex-wrap items-center gap-2 text-[12px]" style={{ color: "var(--status-danger)" }}>
        <span className="min-w-0 [overflow-wrap:anywhere]">{display.message}</span>
        {codeBadge(display.code)}
      </div>
    )
  }
  return (
    <div
      role="alert"
      className="flex min-w-0 flex-wrap items-center justify-between gap-2 rounded-md border p-3 text-[13px]"
      style={{
        borderColor: "color-mix(in srgb, var(--status-danger) 45%, transparent)",
        color: "var(--status-danger)",
        background: "var(--elevated)",
      }}
    >
      <span className="min-w-0 [overflow-wrap:anywhere]">{display.message}</span>
      {codeBadge(display.code)}
    </div>
  )
}
