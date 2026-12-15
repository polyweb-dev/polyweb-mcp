import type { SerperIntentTestResult } from "@/domains/settings"
import { Tag } from "@/shared/ui/Tag"
import type { IntentProbeState } from "../model/useSerperIntentProbe"

const MAX_DETAIL_CHARS = 140
const FAILED = "Connection test failed"

function formatLatency(ms: number): string {
  return ms > 0 && ms < 1 ? "< 1 ms" : `${Math.round(ms).toLocaleString("en-US")} ms`
}

/** A short, plain failure line; structured or empty bodies read as the fallback. */
function cleanDetail(raw: string): string {
  const text = raw.trim()
  if (!text || text.startsWith("{") || text.startsWith("[")) return FAILED
  return text.length > MAX_DETAIL_CHARS ? `${text.slice(0, MAX_DETAIL_CHARS - 1)}…` : text
}

/** `news 92%`, or `null` when the probe picked no vertical. */
function formatDecision(result: SerperIntentTestResult): string | null {
  if (result.selectedSearchType === null) return null
  const share = result.confidence === null ? "" : ` ${Math.round(result.confidence * 100)}%`
  return `${result.selectedSearchType}${share}`
}

const SEPARATOR = <span aria-hidden="true" className="text-[var(--muted)]">·</span>

function renderReachable(result: SerperIntentTestResult) {
  const decision = formatDecision(result)
  return (
    <div role="status" className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 text-[12px]" title={cleanDetail(result.detail)}>
      <Tag tone="success">Reachable</Tag>
      <span className="sr-only">,</span>
      <span className="tnum text-[var(--muted)]">{formatLatency(result.latencyMs)}</span>
      {decision !== null && (
        <>
          {SEPARATOR}
          <span className="sr-only">, selected</span>
          <span className="font-mono text-[12px] text-[var(--text-strong)]">{decision}</span>
        </>
      )}
    </div>
  )
}

/** Inline readout of the last live probe: reachable with its pick, or a sanitized failure. */
export function SerperIntentProbeBadge({ state }: { state: IntentProbeState }) {
  if (state.status === "idle") return null
  if (state.status === "testing") return <span role="status" className="text-[12px] text-[var(--muted)]">Testing…</span>
  if (state.status === "done" && state.result.ok) return renderReachable(state.result)
  const raw = state.status === "error" ? state.message : state.result.detail
  return (
    <div role="alert" className="flex min-w-0 flex-wrap items-center gap-2 text-[12px]">
      <Tag tone="danger">Failed</Tag>
      <span className="min-w-0 break-words text-[var(--status-danger)]">{cleanDetail(raw)}</span>
    </div>
  )
}
