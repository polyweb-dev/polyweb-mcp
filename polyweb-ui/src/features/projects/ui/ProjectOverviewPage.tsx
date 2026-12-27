import { useCallback } from "react"
import { PROJECT_PERMISSIONS, hasPermission, useProjectScope, useProjects, type PermissionAccess } from "@/domains/projects"
import { getProjectProviderView, hasEffectiveRoute } from "@/domains/providers"
import { getProjectOrder } from "@/domains/routing"
import { useScopedResource } from "@/shared/lib/useScopedResource"
import { BudgetWarnings } from "./BudgetWarnings"
import { CacheSavingsHeadline } from "./CacheSavingsHeadline"
import { OverviewRecentActivity } from "./OverviewRecentActivity"
import { OverviewRouteOrder } from "./OverviewRouteOrder"
import { ProjectOverviewHeader } from "./ProjectOverviewHeader"
import { useSetupProgress } from "../model/useSetupProgress"
import { readDismissed, setupSteps } from "../model/setupSteps"
import { ProjectSetupChecklist } from "./ProjectSetupChecklist"
import { ProjectUsageSummary } from "./ProjectUsageSummary"

const TWO_COLUMNS = "grid items-start gap-6 xl:grid-cols-[minmax(0,1fr)_360px]"
const ONE_COLUMN = "grid items-start gap-6"

/** Provider view of the overview page; loads only with providers.read. */
function useProviderView(accountId: string, projectId: string, enabled: boolean) {
  const load = useCallback(
    (signal: AbortSignal) => getProjectProviderView(projectId, signal),
    [projectId]
  )
  const view = useScopedResource({ scopeKey: `overview:${accountId}:${projectId}`, load, enabled })
  const providers = view.status === "ready" ? view.data.providers : []
  return {
    ready: enabled && view.status === "ready",
    readyProviders: enabled && view.status === "ready" ? providers : undefined,
    hasEffective: hasEffectiveRoute(providers),
  }
}

/**
 * Whether the setup guide shows and what it reads. An archived project runs
 * nothing, so it gets no guide and no Playground prompts; a closed guide
 * reads nothing; the Playground step needs search.execute or fetch.execute.
 */
function useSetupGuide({ accountId, projectId, project, access, canReadTraces }: {
  accountId: string
  projectId: string
  project: ReturnType<typeof useProjectScope>["project"]
  access: PermissionAccess | null
  canReadTraces: boolean
}) {
  const active = project !== null && project.status !== "archived"
  const canUsePlayground = active &&
    (hasPermission(access, PROJECT_PERMISSIONS.searchExecute) || hasPermission(access, PROJECT_PERMISSIONS.fetchExecute))
  const show = active && !readDismissed(accountId, projectId)
  const progress = useSetupProgress({
    accountId,
    projectId,
    canReadTraces: show && canReadTraces && canUsePlayground,
    canManageKeys: show && hasPermission(access, PROJECT_PERMISSIONS.tokensManage),
  })
  return { ready: show && progress.ready, canUsePlayground, progress }
}

/**
 * Landing page of one project: its status and the caller's roles, the
 * setup guide while nothing can run, this project's search and fetch
 * figures, its latest traces and its route order. Each block loads only
 * with the permission that reads it.
 */
export function ProjectOverviewPage() {
  const { accountId } = useProjects()
  const { project, projectId, accessState } = useProjectScope()
  const access = accessState.status === "ready" ? accessState.data : null

  const canConfigureProviders = hasPermission(access, PROJECT_PERMISSIONS.providersConfigure)
  const canReadTraces = hasPermission(access, PROJECT_PERMISSIONS.tracesRead)
  const canReadProviders = hasPermission(access, PROJECT_PERMISSIONS.providersRead)
  const loadOrder = useCallback((signal: AbortSignal) => getProjectOrder(projectId, signal), [projectId])
  const order = useScopedResource({ scopeKey: `overview-order:${accountId}:${projectId}`, load: loadOrder, enabled: canReadProviders })
  const providerView = useProviderView(accountId, projectId, canReadProviders)
  const guide = useSetupGuide({ accountId, projectId, project, access, canReadTraces })

  return (
    <section className="flex flex-1 flex-col space-y-6">
      <ProjectOverviewHeader project={project} projectId={projectId} access={access} />

      {guide.ready && providerView.ready && (
        <ProjectSetupChecklist
          key={projectId}
          accountId={accountId}
          projectId={projectId}
          canConfigure={canConfigureProviders}
          steps={setupSteps(projectId, { ...guide.progress, hasEffective: providerView.hasEffective })}
        />
      )}

      <BudgetWarnings accountId={accountId} projectId={projectId} enabled={canReadProviders} />
      <CacheSavingsHeadline accountId={accountId} projectId={projectId} enabled={hasPermission(access, PROJECT_PERMISSIONS.settingsRead)}
        canViewUsage={hasPermission(access, PROJECT_PERMISSIONS.usageRead)}
      />

      {hasPermission(access, PROJECT_PERMISSIONS.usageRead) && (
        <ProjectUsageSummary accountId={accountId} projectId={projectId} order={order.status === "ready" ? order.data : undefined} />
      )}

      <div className={canReadTraces && canReadProviders ? TWO_COLUMNS : ONE_COLUMN}>
        {canReadTraces && <OverviewRecentActivity accountId={accountId} projectId={projectId} canUsePlayground={guide.canUsePlayground} />}
        {canReadProviders && (
          <OverviewRouteOrder
            projectId={projectId}
            order={order}
            providers={providerView.readyProviders}
            canConfigure={canConfigureProviders}
          />
        )}
      </div>
    </section>
  )
}
