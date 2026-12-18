import { Tag } from "@/shared/ui/Tag"
import type { ProbeSummary } from "../model/storageCatalog"

/** One-line probe verdict: a status tag with the latency, or the scrubbed failure reason. */
export function StorageProbeVerdict({ summary }: { summary: ProbeSummary }) {
  return (
    <div role={summary.failed ? "alert" : "status"} className="flex min-w-0 flex-wrap items-center gap-2 text-[12px]">
      {summary.tag !== null && <Tag tone={summary.tone}>{summary.tag}</Tag>}
      <span className={summary.failed ? "min-w-0 break-words text-[var(--status-danger)]" : "tnum text-[var(--muted)]"}>{summary.text}</span>
    </div>
  )
}
