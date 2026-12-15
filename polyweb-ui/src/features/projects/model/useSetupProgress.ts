import { useCallback } from "react"
import { listProjectTraces } from "@/domains/activity"
import { listProjectApiKeys } from "@/domains/projects"
import { useScopedResource } from "@/shared/lib/useScopedResource"

/** Progress of one setup step: done, not done, or unknown (the caller may not read it). */
export type StepState = boolean | null

export interface SetupProgress {
  /** Whether the progress has loaded far enough to show the guide. */
  ready: boolean
  triedSearch: StepState
  agentConnected: StepState
}

/**
 * Reads, from data the API already serves, whether this project has run a
 * call (any trace) and whether an agent or script has used one of its API
 * keys (any key with a last use). Each read runs only with its permission.
 */
export function useSetupProgress({ accountId, projectId, canReadTraces, canManageKeys }: {
  accountId: string
  projectId: string
  canReadTraces: boolean
  canManageKeys: boolean
}): SetupProgress {
  const loadTraces = useCallback((signal: AbortSignal) => listProjectTraces(projectId, { limit: 1 }, signal), [projectId])
  const loadKeys = useCallback((signal: AbortSignal) => listProjectApiKeys(projectId, signal), [projectId])
  const traces = useScopedResource({ scopeKey: `setup-traces:${accountId}:${projectId}`, load: loadTraces, enabled: canReadTraces })
  const keys = useScopedResource({ scopeKey: `setup-keys:${accountId}:${projectId}`, load: loadKeys, enabled: canManageKeys })
  const triedSearch = traces.status === "ready" ? traces.data.items.length > 0 : null
  const agentConnected = keys.status === "ready" ? keys.data.some((key) => key.last_used_at !== null) : null
  const settled = (enabled: boolean, status: string) => !enabled || status === "ready" || status === "error"
  return {
    ready: settled(canReadTraces, traces.status) && settled(canManageKeys, keys.status),
    triedSearch,
    agentConnected,
  }
}
