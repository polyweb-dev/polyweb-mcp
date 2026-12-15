import { useCallback, useEffect, useRef, useState } from "react"
import { testSerperIntentConnection } from "@/domains/settings"
import type { SerperIntentTestRequest, SerperIntentTestResult } from "@/domains/settings"
import { errorMessage } from "@/shared/api/http"

/** One live probe: never run, running, answered, or failed in transport. */
export type IntentProbeState =
  | { status: "idle" }
  | { status: "testing" }
  | { status: "done"; result: SerperIntentTestResult }
  | { status: "error"; message: string }

export interface IntentProbe {
  state: IntentProbeState
  run: (request: SerperIntentTestRequest) => void
  /** Forget the last answer; an in-flight probe can no longer land. */
  reset: () => void
}

const IDLE: IntentProbeState = { status: "idle" }

/** Remove a typed key (literal or URL-encoded) from any message before it can reach the DOM. */
function redact(message: string, key: string | undefined): string {
  if (!key) return message
  const encoded = encodeURIComponent(key)
  const first = message.split(key).join("••••")
  return encoded !== key ? first.split(encoded).join("••••") : first
}

/**
 * Live probe of the unsaved classifier values. A sequence number drops late
 * answers, so an edit or an unmount after the click never shows a stale
 * readout.
 */
export function useSerperIntentProbe(projectId: string): IntentProbe {
  const [entry, setEntry] = useState<{ projectId: string; state: IntentProbeState }>({ projectId, state: IDLE })
  const state = entry.projectId === projectId ? entry.state : IDLE
  const seqRef = useRef(0)
  useEffect(() => () => {
    seqRef.current += 1
  }, [])

  const reset = useCallback(() => {
    seqRef.current += 1
    setEntry({ projectId, state: IDLE })
  }, [projectId])

  const run = useCallback(
    (request: SerperIntentTestRequest) => {
      const seq = ++seqRef.current
      const settle = (next: IntentProbeState) => {
        if (seqRef.current === seq) setEntry({ projectId, state: next })
      }
      settle({ status: "testing" })
      void testSerperIntentConnection(projectId, request).then(
        (result) => settle({ status: "done", result: { ...result, detail: redact(result.detail, request.api_key) } }),
        (error: unknown) => {
          const message = redact(errorMessage(error, "Connection test failed"), request.api_key)
          settle({ status: "error", message })
        }
      )
    },
    [projectId]
  )

  return { state, run, reset }
}
