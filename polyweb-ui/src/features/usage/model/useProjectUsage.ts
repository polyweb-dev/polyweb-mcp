import { useCallback } from "react"
import { getProjectUsage } from "@/domains/usage"
import type { ProjectUsage } from "@/domains/usage"
import type { UsageWindow } from "@/shared/lib/usageWindow"
import { useScopedResource } from "@/shared/lib/useScopedResource"
import type { ScopedResource } from "@/shared/lib/useScopedResource"

/**
 * Usage read of one project, window and provider filter, keyed by all four:
 * a project or filter switch aborts the request and drops its late result.
 */
export function useProjectUsage(accountId: string, projectId: string, window: UsageWindow, provider: string | null): ScopedResource<ProjectUsage> {
  const load = useCallback((signal: AbortSignal) => getProjectUsage(projectId, { window, provider }, signal), [projectId, window, provider])
  return useScopedResource({ scopeKey: `${accountId}:${projectId}:${window}:${provider ?? ""}`, load })
}
