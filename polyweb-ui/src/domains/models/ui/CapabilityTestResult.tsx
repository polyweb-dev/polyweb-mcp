import { formatMs } from "@/shared/lib/formatTime"
import { Tag } from "@/shared/ui/Tag"
import { decisionRows, dimensionText } from "../model/testerFormat"
import type { ModelConnectionTestResponse } from "../model/modelsTypes"

function renderFacts(result: ModelConnectionTestResponse) {
  const dims = dimensionText(result), rows = decisionRows(result.decision)
  return (
    <>
      {dims !== null && <span className={result.dimension_mismatch ? "tnum text-[var(--status-warning)]" : "tnum text-[var(--muted)]"}>{dims}</span>}
      {result.score !== null && <span className="tnum"><span className="text-[var(--muted)]">Score </span><span className="font-medium text-[var(--text-strong)]">{result.score.toFixed(4)}</span></span>}
      {rows.length > 0 && (
        <dl aria-label="Decision" className="flex basis-full flex-wrap gap-x-5 gap-y-1">
          {rows.map(([label, value], index) => (
            <div key={`${label}-${index}`} className="flex gap-1.5"><dt className="text-[var(--muted)]">{label}</dt><dd className="text-[var(--text-strong)]">{value}</dd></div>
          ))}
        </dl>
      )}
    </>
  )
}

/** Outcome of one capability test: reachability, latency, and the dimension, score, or decision it produced. */
export function CapabilityTestResult({ result }: { result: ModelConnectionTestResponse }) {
  const mismatch = result.ok && result.dimension_mismatch
  if (!result.ok) {
    return (
      <div role="alert" className="flex min-w-0 flex-wrap items-center gap-2 text-[12px]">
        <Tag tone="danger">Failed</Tag>
        <span className="min-w-0 break-words text-[var(--status-danger)]">{result.error ?? result.details ?? "Connection test failed"}</span>
      </div>
    )
  }
  return (
    <div role="status" className="flex min-w-0 flex-wrap items-center gap-x-4 gap-y-2 text-[12px]">
      <Tag tone={mismatch ? "warning" : "success"}>{mismatch ? "Dimension mismatch" : "Reachable"}</Tag>
      <span className="sr-only">{", "}</span>
      <span className="tnum text-[var(--muted)]">{formatMs(result.latency_ms)}</span>
      <span className="sr-only">{", "}</span>
      {renderFacts(result)}
    </div>
  )
}
