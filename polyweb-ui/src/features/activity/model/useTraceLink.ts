import { useCallback, useEffect, useRef } from "react"
import { useSearchParams } from "react-router"

const TRACE_PARAM = "trace"

interface TraceOpener {
  selection: { traceId: string } | null
  openTrace: (traceId: string, providerSpanId?: string) => void
  closeTrace: () => void
}

/**
 * Keeps the open trace in the URL (`?trace=<id>`), so the address of the
 * Activity page is a link to that trace: opening one writes it, closing
 * removes it, and arriving with it opens that trace. The link only works for
 * people who can already read this project's activity.
 */
export function useTraceLink(controller: TraceOpener) {
  const [params, setParams] = useSearchParams()
  const linked = params.get(TRACE_PARAM)
  const { openTrace, closeTrace } = controller
  const selectedId = controller.selection?.traceId ?? null

  const writeParam = useCallback((traceId: string | null) => {
    setParams((current) => {
      const next = new URLSearchParams(current)
      if (traceId === null) next.delete(TRACE_PARAM)
      else next.set(TRACE_PARAM, traceId)
      return next
    }, { replace: true })
  }, [setParams])

  // Only a new link opens a trace; a close clears the selection before the
  // URL drops the id, and must not reopen it in between.
  const handled = useRef<string | null>(null)
  const linkedRef = useRef(linked)
  useEffect(() => { linkedRef.current = linked })
  useEffect(() => {
    if (linked === handled.current) return
    handled.current = linked
    if (linked !== null && linked !== selectedId) openTrace(linked)
  }, [linked, selectedId, openTrace])

  const open = useCallback((traceId: string, providerSpanId?: string) => {
    handled.current = traceId
    openTrace(traceId, providerSpanId)
    writeParam(traceId)
  }, [openTrace, writeParam])

  const close = useCallback(() => {
    // The id still in the URL counts as handled until the URL drops it.
    handled.current = linkedRef.current
    closeTrace()
    writeParam(null)
  }, [closeTrace, writeParam])

  return { open, close }
}

/** Address of one trace on the Activity page of its project. */
export function traceLink(origin: string, projectId: string, traceId: string): string {
  return `${origin}/p/${encodeURIComponent(projectId)}/activity?${TRACE_PARAM}=${encodeURIComponent(traceId)}`
}
