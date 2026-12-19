import { useCallback, useEffect, useRef } from "react"
import { useNavigate, useSearchParams } from "react-router"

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
 *
 * Opening a trace adds a history entry, so browser Back closes it and stays
 * on Activity; closing it from the page goes back over that entry. A trace
 * opened from a pasted link, or opened over another trace, replaces instead.
 */
export function useTraceLink(controller: TraceOpener) {
  const [params, setParams] = useSearchParams()
  const navigate = useNavigate()
  // `?trace=` and `?trace=%20` name no trace.
  const linked = params.get(TRACE_PARAM)?.trim() || null
  const { openTrace, closeTrace } = controller
  const selectedId = controller.selection?.traceId ?? null

  const writeParam = useCallback((traceId: string | null, push = false) => {
    setParams((current) => {
      const next = new URLSearchParams(current)
      if (traceId === null) next.delete(TRACE_PARAM)
      else next.set(TRACE_PARAM, traceId)
      return next
    }, { replace: !push })
  }, [setParams])
  // Whether the current history entry is one `open` pushed.
  const pushed = useRef(false)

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

  // The id left the URL while the trace was open (Back, or the Activity link):
  // close the dialog too.
  const seen = useRef(linked)
  useEffect(() => {
    const before = seen.current
    seen.current = linked
    if (before !== null && linked === null) pushed.current = false
    if (before !== null && linked === null && selectedId !== null) closeTrace()
  }, [linked, selectedId, closeTrace])

  const open = useCallback((traceId: string, providerSpanId?: string) => {
    handled.current = traceId
    openTrace(traceId, providerSpanId)
    const push = linkedRef.current === null
    if (push) pushed.current = true
    writeParam(traceId, push)
  }, [openTrace, writeParam])

  const close = useCallback(() => {
    // The id still in the URL counts as handled until the URL drops it.
    handled.current = linkedRef.current
    seen.current = null
    closeTrace()
    if (pushed.current) {
      pushed.current = false
      void navigate(-1)
    } else writeParam(null)
  }, [closeTrace, navigate, writeParam])

  return { open, close }
}

/** Address of one trace on the Activity page of its project. */
export function traceLink(origin: string, projectId: string, traceId: string): string {
  return `${origin}/p/${encodeURIComponent(projectId)}/activity?${TRACE_PARAM}=${encodeURIComponent(traceId)}`
}
