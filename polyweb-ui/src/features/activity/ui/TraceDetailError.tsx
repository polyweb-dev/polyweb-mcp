import { Info } from "lucide-react"
import type { TraceDetail } from "@/domains/activity"
import { formatCacheOnlyMiss, parseCacheOnlyMissMessage } from "@/shared/lib/cacheProvenance"

/** Plain words for an error that recorded only its type, e.g. `http_error`. */
function humanize(type: string): string {
  const words = type.replace(/[_.-]+/g, " ").trim()
  return words === "" ? "The request failed" : words.charAt(0).toUpperCase() + words.slice(1)
}

/** Plain-language failure callout for a trace that did not complete. */
export function TraceDetailError({ trace }: { trace: TraceDetail }) {
  if (trace.error === null) return null
  if (trace.error.type === "cache_only_miss") {
    const bypass = trace.cacheBypassReason ?? (trace.cacheHitTier === "bypass" ? "cache_bypass" : undefined)
    const copy = parseCacheOnlyMissMessage(formatCacheOnlyMiss(504, { code: "cache_only_miss", bypass_reason: bypass }) ?? "")!
    return (
      <div role="status" className="flex flex-col gap-1 rounded-md border border-[var(--status-warning)]/35 bg-[var(--elevated)] px-3 py-2.5 text-[13px]">
        <div className="flex items-center gap-2 font-medium text-[var(--status-warning)]">
          <Info aria-hidden="true" className="size-4 shrink-0" />
          <span>{copy.title}</span>
        </div>
        <p className="m-0 text-[12px] leading-5 text-[var(--text)]">{copy.body}</p>
      </div>
    )
  }
  const message = trace.error.message.trim()
  const display = message === "" || message === trace.error.type ? humanize(trace.error.type) : message
  return (
    <p
      role="alert"
      className="rounded-md border p-3 text-[13px]"
      style={{
        borderColor: "color-mix(in srgb, var(--status-danger) 45%, transparent)",
        color: "var(--status-danger)",
        background: "var(--elevated)",
      }}
    >
      {display}
    </p>
  )
}
