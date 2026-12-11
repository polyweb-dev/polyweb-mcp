import { AlertTriangle, CheckCircle2, XCircle } from "lucide-react"
import type { CacheConnectionTestResult } from "@/domains/cache"

/** Compact inline badge summarizing the outcome of a cache infrastructure probe. */
export function SystemCacheTestBadge({ result }: { result: CacheConnectionTestResult | undefined }) {
  if (!result) return null
  const isWarn = result.ok && result.dimensionMismatch
  const color = !result.ok
    ? "text-[var(--status-danger)]"
    : isWarn
      ? "text-[var(--status-warning)]"
      : "text-[var(--status-healthy)]"

  return (
    <div
      role="status"
      className={`flex flex-wrap items-center gap-1.5 text-[12px] ${color}`}
    >
      {!result.ok ? (
        <XCircle className="size-3.5 shrink-0" aria-hidden="true" />
      ) : isWarn ? (
        <AlertTriangle className="size-3.5 shrink-0" aria-hidden="true" />
      ) : (
        <CheckCircle2 className="size-3.5 shrink-0" aria-hidden="true" />
      )}
      <span>{result.detail}</span>
      <span className="tnum text-[var(--muted)]">({Math.round(result.latencyMs)} ms)</span>
      {result.detectedDimensions !== null && (
        <span className="tnum text-[var(--muted)]">· {result.detectedDimensions}d</span>
      )}
    </div>
  )
}
