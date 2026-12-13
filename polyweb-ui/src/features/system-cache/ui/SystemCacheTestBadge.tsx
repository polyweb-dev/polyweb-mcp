import type { CacheConnectionTestResponse } from "@/domains/cache/model/systemCacheTypes"
import { Tag } from "@/shared/ui/Tag"
import { formatMs } from "../model/systemCacheForm"
import type { ProbeState } from "../model/useSystemCacheController"

const MAX_BADGE_CHARS = 140
function cleanText(raw: string, fallback: string): string {
  const text = raw.replace(/\s+/g, " ").trim().replace(/\.+$/, "")
  if (!text || text.startsWith("{") || text.startsWith("[")) return fallback
  return text.length > MAX_BADGE_CHARS ? `${text.slice(0, MAX_BADGE_CHARS - 3)}…` : text
}
function renderSuccess(result: CacheConnectionTestResponse) {
  const mismatch = result.dimension_mismatch && result.detected_dimensions !== null && result.configured_dimensions !== null
  const dim = mismatch ? `Detected ${result.detected_dimensions}d, configured ${result.configured_dimensions}d` : result.detected_dimensions !== null ? `${result.detected_dimensions}d` : null
  return (
    <div role="status" title={cleanText(result.detail, "Reachable")} className="flex min-w-0 flex-wrap items-center gap-2 text-[12px]">
      <Tag tone={mismatch ? "warning" : "success"}>{mismatch ? "Dimension mismatch" : "Reachable"}</Tag>
      <span className="tnum text-[var(--muted)]">{formatMs(result.latency_ms)}</span>
      {dim !== null && <span className={mismatch ? "tnum text-[var(--status-warning)]" : "tnum text-[var(--muted)]"}>{dim}</span>}
    </div>
  )
}
/** Concise inline connection probe readout (zero duplicate metadata, safe wrapping). */
export function SystemCacheTestBadge({ state }: { state: ProbeState | undefined }) {
  if (!state) return null
  if (state.status === "testing") return <span role="status" className="text-[12px] text-[var(--muted)]">Testing…</span>
  if (state.status === "done" && state.result.ok) return renderSuccess(state.result)
  const raw = state.status === "error" ? state.message : state.result.detail
  return (
    <div role="alert" className="flex min-w-0 flex-wrap items-center gap-2 text-[12px]">
      <Tag tone="danger">Failed</Tag>
      <span className="min-w-0 break-words text-[var(--status-danger)]">{cleanText(raw, "Connection probe failed")}</span>
    </div>
  )
}
