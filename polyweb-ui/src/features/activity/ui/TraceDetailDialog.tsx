import {
  deriveProviderAttempts,
  type TraceDetail,
  type TraceOutput,
  type TraceProviderAttempt,
} from "@/domains/activity"
import { formatDateTime } from "@/shared/lib/formatTime"
import { Button } from "@/shared/ui/button"
import { JsonViewer } from "@/shared/ui/JsonViewer"
import { Modal } from "@/shared/ui/Modal"
import { Tag } from "@/shared/ui/Tag"
import { TraceCopyJsonButton } from "./TraceCopyJsonButton"
import { TraceCopyLinkButton } from "./TraceCopyLinkButton"
import { TraceDetailError } from "./TraceDetailError"
import { TraceDetailSection } from "./TraceDetailSection"
import { TraceDetailSummary } from "./TraceDetailSummary"
import type { RankingMode } from "./TraceRankingExplanation"
import { TraceInspectionWorkspace } from "./TraceInspectionWorkspace"

export interface TraceDetailDialogProps {
  trace: TraceDetail | null
  accountId?: string
  isOpen: boolean
  /** `missing` is the project's 404: the trace is not in this project. */
  status: "loading" | "ready" | "error" | "missing"
  error: string | null
  /** Provider span this dialog is scoped to; null shows the whole trace. */
  providerSpanId?: string | null
  onClose: () => void
  onRetry: () => void
}

/** Provider-scoped view reads the attempt's own results as a search output. */
function scopedOutput(trace: TraceDetail, spanId: string | null): TraceOutput | null {
  const attempt = deriveProviderAttempts(trace.stages, trace.provider).find(
    (candidate) => candidate.spanId === spanId
  )
  if (attempt === undefined) return trace.output
  if (trace.output === null && attempt.results.length === 0) return null
  return { kind: "search_results", query: trace.input ?? "", results: attempt.results }
}

function attemptFor(trace: TraceDetail, spanId: string | null): TraceProviderAttempt | null {
  if (spanId === null) return null
  return (
    deriveProviderAttempts(trace.stages, trace.provider).find(
      (candidate) => candidate.spanId === spanId
    ) ?? null
  )
}

/** "Search · Nov 7, 11:35 AM": what ran and when, the one line under the title. */
function subtitleOf(trace: TraceDetail | null): string | undefined {
  if (trace === null) return undefined
  const operation = trace.operation === "fetch" ? "Fetch" : trace.operation === "search" ? "Search" : null
  const parsed = new Date(trace.startedAt)
  const time = Number.isNaN(parsed.getTime()) ? null : formatDateTime(trace.startedAt)
  const parts = [operation, time].filter((part): part is string => part !== null)
  return parts.length === 0 ? undefined : parts.join(" · ")
}

/** The recorded query or URL; a metadata-only trace says so with one quiet tag. */
function inputValue(trace: TraceDetail) {
  if (trace.input === null) {
    const noun = trace.operation === "fetch" ? "URL" : "Query"
    const optionsOmitted = trace.request === null && trace.requestOptions === null && trace.providerOptions === null
    return (
      <div className="flex min-w-0 flex-col gap-0.5">
        <span className="inline-flex flex-wrap items-center gap-2">
          <span className="text-[12px] text-[var(--muted)]">{noun} not stored</span>
          <Tag title="Only timing and metadata were stored for this trace">Metadata only</Tag>
        </span>
        {optionsOmitted && (
          <span className="text-[11px] text-[var(--muted)]">
            Request options not stored under metadata-only or zero-data-retention policy
          </span>
        )}
      </div>
    )
  }
  return (
    <p
      title={trace.input}
      className="m-0 mono max-h-[108px] overflow-y-auto pr-1 text-[12px] leading-[18px] text-[var(--text)] whitespace-pre-wrap [overflow-wrap:anywhere]"
    >
      {trace.input}
    </p>
  )
}

/**
 * The Request view: the whole request as sent when the server recorded it
 * (credentials and personal data masked), else the older sanitized options.
 */
function requestOptionsSection(trace: TraceDetail) {
  const full = trace.request
  const options = full ?? trace.requestOptions ?? trace.providerOptions
  if (options === null) return null
  const title = full === null ? "Request options" : "Request"
  return (
    <section
      aria-label={title}
      className="min-w-0 rounded-md border border-[var(--border-subtle)] bg-[var(--surface)] px-3 py-2"
    >
      <div className="mb-1.5 flex items-center justify-between gap-2">
        <h4 className="m-0 text-[11px] leading-4 text-[var(--muted)]">{title}</h4>
        {full === null
          ? <Tag title="Secrets and credentials are stripped before persistence">Sanitized</Tag>
          : <Tag title="Credentials, emails, phone and card numbers, and IP addresses are masked">Masked</Tag>}
      </div>
      <JsonViewer
        value={options}
        ariaLabel={`${title} JSON`}
        // The full request nests one level deeper (provider_options.<provider>.…).
        defaultExpandedDepth={full === null ? 3 : 4}
        tabIndex={0}
        className="max-h-[min(45svh,380px)] overflow-y-auto overscroll-contain rounded-sm pr-1 [scrollbar-color:var(--scrollbar-thumb-hover)_var(--elevated)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--signal)]/50"
      />
    </section>
  )
}

/** The load error without its trailing period, as it reads inside a sentence. */
function errorText(error: string | null): string | undefined {
  return error?.replace(/\.$/, "")
}

interface ReadyViewOptions {
  trace: TraceDetail
  accountId?: string
  attempt: TraceProviderAttempt | null
  providerSpanId: string | null
}

/**
 * The decoded detail, top to bottom: what was asked beside the summary rail
 * (status, provider, time, results), any failure, then one workspace that
 * switches between the recorded results and the stage timeline.
 */
function readyView({ trace, accountId, attempt, providerSpanId }: ReadyViewOptions) {
  // Only a fused fanout is ranking across providers; a single-provider trace
  // (or one provider picked out of a fanout) shows that provider's own order.
  const mode: RankingMode =
    attempt !== null || trace.provider !== "aggregated" ? "provider" : "fusion"
  return (
    <div className="flex min-w-0 flex-col gap-3 text-[13px]">
      <div className="grid min-w-0 gap-2 sm:grid-cols-[minmax(0,0.9fr)_minmax(0,1.1fr)] sm:items-stretch">
        <TraceDetailSection title={trace.operation === "fetch" ? "URL" : "Query"}>
          {inputValue(trace)}
        </TraceDetailSection>
        <TraceDetailSummary trace={trace} attempt={attempt} accountId={accountId} />
      </div>
      <TraceDetailError trace={trace} />
      <TraceInspectionWorkspace
        key={`${trace.traceId}:${providerSpanId ?? "all"}`}
        trace={trace}
        output={scopedOutput(trace, providerSpanId)}
        attempt={attempt}
        mode={mode}
        actions={<span className="flex gap-1.5"><TraceCopyLinkButton traceId={trace.traceId} /><TraceCopyJsonButton trace={trace} /></span>}
        request={attempt === null ? requestOptionsSection(trace) ?? undefined : undefined}
      />
    </div>
  )
}

/**
 * Trace detail. The dialog sizes to its content: a short trace stays short,
 * and a long result list or timeline scrolls inside its own pane. Scoped to a
 * provider attempt, the results show that attempt's response instead.
 */
export function TraceDetailDialog({
  trace,
  accountId,
  isOpen,
  status,
  error,
  providerSpanId = null,
  onClose,
  onRetry,
}: TraceDetailDialogProps) {
  if (!isOpen) return null

  return (
    <Modal
      isOpen={isOpen}
      onClose={onClose}
      title="Trace detail"
      subtitle={status === "ready" ? subtitleOf(trace) : undefined}
      maxWidth="7xl"
    >
      {status === "loading" && (
        <p className="text-[13px] text-[var(--muted)]" role="status">
          Loading trace detail...
        </p>
      )}

      {status === "error" && (
        <div className="space-y-3">
          <p role="alert" className="text-[13px]" style={{ color: "var(--status-danger)" }}>
            Trace detail unavailable: {errorText(error)}
          </p>
          <Button variant="outline" size="form" onClick={onRetry}>
            Retry
          </Button>
        </div>
      )}

      {status === "missing" && (
        <p role="alert" className="text-[13px] text-[var(--muted)]">
          {errorText(error)}
        </p>
      )}

      {status === "ready" &&
        trace !== null &&
        readyView({ trace, accountId, attempt: attemptFor(trace, providerSpanId), providerSpanId })}
    </Modal>
  )
}
