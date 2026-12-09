import { useCallback, useEffect, useRef, useState } from "react"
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

function useUpdatePlanQuery(): {
  readonly state: UpdatesLoadState
  readonly refreshing: boolean
  readonly reload: () => void
  readonly refreshInBackground: () => void
} {
  const [state, setState] = useState<UpdatesLoadState>({ kind: "loading" })
  const [refreshing, setRefreshing] = useState(false)
  const [reloadNonce, setReloadNonce] = useState(0)
  const backgroundRef = useRef(false)

  const reload = useCallback(() => {
    backgroundRef.current = false
    setState((prev) => (prev.kind === "ready" ? prev : { kind: "loading" }))
    setRefreshing(true)
    setReloadNonce((prev) => prev + 1)
  }, [])

  const refreshInBackground = useCallback(() => {
    backgroundRef.current = true
    setReloadNonce((prev) => prev + 1)
  }, [])

  useEffect(() => {
    let cancelled = false
    const isBackground = backgroundRef.current
    fetchUpdatePlan()
      .then((data) => {
        if (!cancelled) {
          setState({ kind: "ready", data })
          setRefreshing(false)
        }
      })
      .catch((reason: unknown) => {
        if (!cancelled) {
          setRefreshing(false)
          if (!isBackground) {
            setState({ kind: "error", message: errorMessage(reason, "Failed to load update status.") })
          }
        }
      })
    return () => {
      cancelled = true
    }
  }, [reloadNonce])

  return { state, refreshing, reload, refreshInBackground }
}

function useUpdaterProgressPolling(
  session: StoredProgressSession | null,
  onTerminal: () => void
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
          onTerminal()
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
  }, [session, onTerminal])

  return { liveJob, pollError }
}

function useServerActiveJobPolling(active: boolean, onTick: () => void): void {
  useEffect(() => {
    if (!active) return
    const timer = window.setInterval(onTick, 2500)
    return () => window.clearInterval(timer)
  }, [active, onTick])
}

export function useSystemUpdates() {
  const [starting, setStarting] = useState(false)
  const [startError, setStartError] = useState<string | null>(null)
  const [session, setSession] = useState<StoredProgressSession | null>(() => readStoredSession())
  const pendingKeyRef = useRef<{ readonly target: string; readonly key: string } | null>(null)

  const { state, refreshing, reload, refreshInBackground } = useUpdatePlanQuery()
  const handleTerminal = useCallback(() => {
    setSession(null)
    refreshInBackground()
  }, [refreshInBackground])
  const { liveJob, pollError } = useUpdaterProgressPolling(session, handleTerminal)

  const serverJob = state.kind === "ready" ? state.data.active_job : null
  const displayedJob = liveJob ?? serverJob
  const jobActive = displayedJob !== null && !isTerminalJobStatus(displayedJob.status)
  const pollServerJob = session === null && serverJob !== null && !isTerminalJobStatus(serverJob.status)
  useServerActiveJobPolling(pollServerJob, refreshInBackground)

  const triggerUpdate = useCallback(
    async (targetVersion: string, channel?: PublishedChannel) => {
      if (starting || jobActive) return
      setStarting(true)
      setStartError(null)
      try {
        const existing = pendingKeyRef.current
        const idempotencyKey =
          existing !== null && existing.target === targetVersion
            ? existing.key
            : `${targetVersion}-${Date.now()}`
        pendingKeyRef.current = { target: targetVersion, key: idempotencyKey }
        const started = await startSystemUpdate(targetVersion, channel, idempotencyKey)
        pendingKeyRef.current = null
        if (started.progress_token !== null) {
          const nextSession: StoredProgressSession = {
            jobId: started.job_id,
            progressToken: started.progress_token,
            progressUrl: started.progress_url,
          }
          writeStoredSession(nextSession)
          setSession(nextSession)
        } else {
          refreshInBackground()
        }
      } catch (reason) {
        setStartError(errorMessage(reason, "Unable to start update."))
      } finally {
        setStarting(false)
      }
    },
    [starting, jobActive, refreshInBackground]
  )

  return {
    state,
    refreshing,
    starting,
    startError,
    session,
    liveJob,
    displayedJob,
    jobActive,
    pollError,
    reload,
    triggerUpdate,
  }
}
