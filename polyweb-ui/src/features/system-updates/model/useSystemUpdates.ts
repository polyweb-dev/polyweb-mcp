import { useCallback, useEffect, useState } from "react"
import {
  fetchUpdatePlan,
  fetchUpdaterProgress,
  startSystemUpdate,
  type JobStatus,
  type PublishedChannel,
  type SystemUpdatePlanResponse,
  type UpdateJobRecord,
} from "@/domains/release"

const PROGRESS_SESSION_KEY = "polyweb.updater.active_session"
const TERMINAL_STATUSES: ReadonlySet<JobStatus> = new Set([
  "completed",
  "rolled_back",
  "failed",
  "halted_operator_required",
])

interface StoredProgressSession {
  readonly jobId: string
  readonly progressToken: string
  readonly progressUrl: string
}

export type UpdatesLoadState =
  | { readonly kind: "loading" }
  | { readonly kind: "error"; readonly message: string }
  | { readonly kind: "ready"; readonly data: SystemUpdatePlanResponse }

function isStoredSession(value: unknown): value is StoredProgressSession {
  if (typeof value !== "object" || value === null) return false
  const record = value as Record<string, unknown>
  return (
    typeof record.jobId === "string" &&
    typeof record.progressToken === "string" &&
    typeof record.progressUrl === "string"
  )
}

function readStoredSession(): StoredProgressSession | null {
  try {
    const raw = window.sessionStorage.getItem(PROGRESS_SESSION_KEY)
    if (!raw) return null
    const parsed: unknown = JSON.parse(raw)
    if (!isStoredSession(parsed)) return null
    return {
      jobId: parsed.jobId,
      progressToken: parsed.progressToken,
      progressUrl: parsed.progressUrl,
    }
  } catch {
    return null
  }
}

function writeStoredSession(session: StoredProgressSession | null): void {
  try {
    if (session === null) {
      window.sessionStorage.removeItem(PROGRESS_SESSION_KEY)
    } else {
      window.sessionStorage.setItem(PROGRESS_SESSION_KEY, JSON.stringify(session))
    }
  } catch {
    // Ignore storage quota / private-browsing errors.
  }
}

export function isTerminalJobStatus(status: JobStatus): boolean {
  return TERMINAL_STATUSES.has(status)
}

function errorMessage(reason: unknown, fallback: string): string {
  return reason instanceof Error ? reason.message : fallback
}

function useUpdatePlanQuery(): { readonly state: UpdatesLoadState; readonly reload: () => void } {
  const [state, setState] = useState<UpdatesLoadState>({ kind: "loading" })
  const [reloadNonce, setReloadNonce] = useState(0)

  const reload = useCallback(() => {
    setState({ kind: "loading" })
    setReloadNonce((prev) => prev + 1)
  }, [])

  useEffect(() => {
    let cancelled = false
    fetchUpdatePlan()
      .then((data) => {
        if (!cancelled) setState({ kind: "ready", data })
      })
      .catch((reason: unknown) => {
        if (!cancelled) {
          setState({ kind: "error", message: errorMessage(reason, "Failed to load update status.") })
        }
      })
    return () => {
      cancelled = true
    }
  }, [reloadNonce])

  return { state, reload }
}

function useUpdaterProgressPolling(
  session: StoredProgressSession | null,
  onClearSession: () => void
): { readonly liveJob: UpdateJobRecord | null; readonly pollError: string | null } {
  const [liveJob, setLiveJob] = useState<UpdateJobRecord | null>(null)
  const [pollError, setPollError] = useState<string | null>(null)

  useEffect(() => {
    if (session === null) return
    let cancelled = false

    const pollOnce = async () => {
      try {
        const record = await fetchUpdaterProgress(session.progressUrl, session.progressToken)
        if (cancelled) return
        setLiveJob(record)
        setPollError(null)
        if (isTerminalJobStatus(record.status)) {
          writeStoredSession(null)
          onClearSession()
        }
      } catch (reason) {
        if (!cancelled) {
          setPollError(
            errorMessage(reason, "Waiting for host updater while Polyweb restarts…")
          )
        }
      }
    }

    void pollOnce()
    const timer = window.setInterval(() => void pollOnce(), 2500)
    return () => {
      cancelled = true
      window.clearInterval(timer)
    }
  }, [session, onClearSession])

  return { liveJob, pollError }
}

export function useSystemUpdates() {
  const [starting, setStarting] = useState(false)
  const [startError, setStartError] = useState<string | null>(null)
  const [session, setSession] = useState<StoredProgressSession | null>(() => readStoredSession())

  const { state, reload } = useUpdatePlanQuery()
  const clearSession = useCallback(() => setSession(null), [])
  const { liveJob, pollError } = useUpdaterProgressPolling(session, clearSession)

  const triggerUpdate = useCallback(
    async (targetVersion: string, channel?: PublishedChannel) => {
      if (starting) return
      setStarting(true)
      setStartError(null)
      try {
        const idempotencyKey = `${targetVersion}-${Date.now()}`
        const started = await startSystemUpdate(targetVersion, channel, idempotencyKey)
        if (started.progress_token !== null) {
          const nextSession: StoredProgressSession = {
            jobId: started.job_id,
            progressToken: started.progress_token,
            progressUrl: started.progress_url,
          }
          writeStoredSession(nextSession)
          setSession(nextSession)
        }
      } catch (reason) {
        setStartError(errorMessage(reason, "Unable to start update."))
      } finally {
        setStarting(false)
      }
    },
    [starting]
  )

  return {
    state,
    starting,
    startError,
    session,
    liveJob,
    pollError,
    reload,
    triggerUpdate,
  }
}
