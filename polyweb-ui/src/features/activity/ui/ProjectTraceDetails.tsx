import type { TraceUnavailableReason } from "@/domains/execution"
import { PROJECT_PERMISSIONS, hasPermission, useProjectScope, useProjectsOptional } from "@/domains/projects"
import { useProjectTraceDetail } from "../model/useProjectTraceDetail"
import { TraceDetailDialog } from "./TraceDetailDialog"

export interface ProjectTraceDetailsProps {
  /** Trace of the call; null when there is none to read. */
  traceId: string | null
  /** Why `traceId` is null: tracing recorded none, or the result predates trace links. */
  reason?: TraceUnavailableReason
  accountId?: string
  onClose: () => void
}

/**
 * The Activity trace inspector for one known trace of the URL project, open
 * while mounted. Other screens (the Playground) open it for the call they
 * just made; a missing or metadata-only trace explains what is unavailable.
 */
export function ProjectTraceDetails({
  traceId,
  reason,
  accountId: explicitAccountId,
  onClose,
}: ProjectTraceDetailsProps) {
  const { projectId, accessState } = useProjectScope()
  const { accountId: projectsAccountId } = useProjectsOptional()
  const accountId = explicitAccountId ?? (projectsAccountId || undefined)
  const access = accessState.status === "ready" ? accessState.data : null
  const state = useProjectTraceDetail({
    projectId,
    traceId,
    ...(reason === undefined ? {} : { reason }),
    canReadTraces: hasPermission(access, PROJECT_PERMISSIONS.tracesRead),
  })
  return (
    <TraceDetailDialog
      isOpen
      trace={state.detail}
      accountId={accountId}
      status={state.status}
      error={state.error}
      onClose={onClose}
      onRetry={state.retry}
    />
  )
}
