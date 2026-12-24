/**
 * Plain-language explanation of an absent trace payload.
 *
 * The project trace policy can store metadata only, or redact the results, so
 * the detail explains the absence from the trace itself; it never reads the
 * project settings.
 */
import type { TraceDetail } from "./types"

export const TRACE_METADATA_ONLY_MESSAGE =
  "This trace stored metadata only. The project's trace policy did not capture the query or the results."
export const TRACE_SCRAPECREATORS_PRIVACY_MESSAGE =
  "ScrapeCreators traces store metadata only. Queries, full URLs, cursors, response payloads, and vendor diagnostics are suppressed at capture time."
export const TRACE_RESULTS_NOT_STORED_MESSAGE = "The results of this trace were not stored."
export const TRACE_NOT_IN_PROJECT_MESSAGE = "This trace is not available in this project."
export const TRACE_NOT_RECORDED_MESSAGE =
  "No trace was recorded for this request, so its details are not available."
export const TRACE_NOT_SAVED_MESSAGE =
  "This result was saved before trace links were kept. Run the search again to see its details."

/** Return the notice for an absent payload, or `null` when nothing is missing. */
export function tracePayloadNotice(
  trace: Pick<TraceDetail, "input" | "output" | "outcome"> & { provider?: string | null }
): string | null {
  if (trace.input === null && trace.output === null) {
    return trace.provider === "scrapecreators"
      ? TRACE_SCRAPECREATORS_PRIVACY_MESSAGE
      : TRACE_METADATA_ONLY_MESSAGE
  }
  if (trace.output === null && trace.outcome === "success") return TRACE_RESULTS_NOT_STORED_MESSAGE
  return null
}
