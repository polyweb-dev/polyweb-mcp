import { useCallback, useMemo } from "react"
import { PROJECT_PERMISSIONS, SYSTEM_PERMISSIONS, hasPermission, useProjectScope, useProjectsOptional } from "@/domains/projects"
import { getProjectProviderView } from "@/domains/providers"
import type { ProjectProvider } from "@/domains/providers"
import { getProjectOrder } from "@/domains/routing"
import { getProjectSettings } from "@/domains/settings"
import { useScopedResource } from "@/shared/lib/useScopedResource"
import { PlaygroundPersistGate } from "@/store/PlaygroundPersistGate"
import {
  DEFAULT_SCRAPECREATORS_POLICY,
  policyFromProjectSettings,
} from "../model/scrapecreatorsDraft"
import type { RenderTraceDetails } from "../model/traceDetailsSlot"
import type { PlaygroundScope } from "../model/usePlaygroundController"
import { projectOrderProviders } from "../model/projectOrderProviders"
import { PlaygroundPage } from "./PlaygroundPage"

const NO_PROVIDERS: readonly ProjectProvider[] = []

interface ProjectPlaygroundPageProps {
  accountId: string
  /** The project trace inspector that View details opens. */
  renderTraceDetails: RenderTraceDetails
}

/**
 * Playground page of the URL project.
 *
 * The project's playground store and execution scope live one level up
 * (`ProjectPlaygroundScope`), so leaving the page keeps an in-flight request;
 * this page waits for the store's rehydration only. The provider view loads
 * with the scoped-resource pattern under `accountId:projectId`; without
 * `providers.read` the picker offers Auto (and All for search) only.
 */
export function ProjectPlaygroundPage({ accountId, renderTraceDetails }: ProjectPlaygroundPageProps) {
  const { projectId, accessState } = useProjectScope()
  const { systemAccess } = useProjectsOptional()
  const access = accessState.status === "ready" ? accessState.data : null
  const canReadProviders = hasPermission(access, PROJECT_PERMISSIONS.providersRead)
  const canReadSettings = hasPermission(access, PROJECT_PERMISSIONS.settingsRead)
  const scopeKey = `${accountId}:${projectId}`
  const load = useCallback(async (signal: AbortSignal) => {
    const [view, order] = await Promise.all([
      getProjectProviderView(projectId, signal),
      getProjectOrder(projectId, signal),
    ])
    return projectOrderProviders(order, view.providers)
  }, [projectId])
  const loadSettings = useCallback(
    (signal: AbortSignal) => getProjectSettings(projectId, signal),
    [projectId],
  )
  const view = useScopedResource({ scopeKey, load, enabled: canReadProviders })
  const settings = useScopedResource({ scopeKey, load: loadSettings, enabled: canReadSettings })
  const scrapecreatorsPolicy = useMemo(
    () => (settings.status === "ready" ? policyFromProjectSettings(settings.data) : DEFAULT_SCRAPECREATORS_POLICY),
    [settings],
  )

  const scope = useMemo<PlaygroundScope>(
    () => ({
      projectId,
      providers: view.status === "ready" && canReadProviders ? view.data.providers : NO_PROVIDERS,
      orderedProviders: view.status === "ready" && canReadProviders ? view.data.byOperation : undefined,
      systemDisabledProviders: view.status === "ready" && canReadProviders ? view.data.systemDisabledByOperation : undefined,
      providersLoading: canReadProviders && view.status === "loading",
      providersReady: canReadProviders && view.status === "ready",
      providersError: canReadProviders && view.status === "error",
      retryProviders: () => {
        void view.reload()
      },
      canSearch: hasPermission(access, PROJECT_PERMISSIONS.searchExecute),
      canFetch: hasPermission(access, PROJECT_PERMISSIONS.fetchExecute),
      canManageSettings: hasPermission(access, PROJECT_PERMISSIONS.settingsWrite),
      canEditSystem: hasPermission(systemAccess, SYSTEM_PERMISSIONS.settingsWrite),
      scrapecreatorsPolicy,
    }),
    [view, canReadProviders, access, systemAccess, projectId, scrapecreatorsPolicy]
  )

  return (
    <PlaygroundPersistGate>
      <PlaygroundPage scope={scope} renderTraceDetails={renderTraceDetails} />
    </PlaygroundPersistGate>
  )
}
