import { SYSTEM_PERMISSIONS, hasPermission, useProjects } from "@/domains/projects"
import { Section } from "@/shared/ui/Section"
import { useCacheSettingsData } from "../../model/useCacheSettingsData"
import type { ProjectSettingsController } from "../../model/useProjectSettingsController"
import { CacheEntriesSection } from "./CacheEntriesSection"
import { CacheMetricsSection } from "./CacheMetricsSection"
import { ProjectCachePolicySection } from "./ProjectCachePolicySection"
import { SystemCacheInfraSection } from "./SystemCacheInfraSection"

export interface CacheSettingsPanelProps {
  accountId: string
  projectId: string
  canWriteProject: boolean
  controller: ProjectSettingsController
}

function projectPolicyBlock(
  controller: ProjectSettingsController,
  canWriteProject: boolean
) {
  if (controller.settings.status === "ready") {
    return (
      <ProjectCachePolicySection
        fields={controller.settings.data.fields}
        editable={canWriteProject}
        controller={controller}
      />
    )
  }
  return (
    <Section
      title="Project cache policy"
      description="Controls exact search and canonical URL caching, tenant scope isolation, and category TTLs for this project"
      panel
    >
      {controller.settings.status === "loading" ? (
        <p role="status" className="p-4 text-[13px] text-[var(--muted)]">
          Loading project cache policy…
        </p>
      ) : (
        <p role="alert" className="p-4 text-[13px] text-[var(--status-danger)]">
          Could not load project cache policy.
        </p>
      )}
    </Section>
  )
}

/**
 * Caching tab inside Project Settings: hit-rate telemetry & category cleanup,
 * project-level TTL/semantic thresholds, inspectable cached entries, and
 * system-wide vector DB / embedding / reranker / SystemOne configuration.
 */
export function CacheSettingsPanel({
  accountId,
  projectId,
  canWriteProject,
  controller,
}: CacheSettingsPanelProps) {
  const { systemAccess } = useProjects()
  const canReadSystem = hasPermission(systemAccess, SYSTEM_PERMISSIONS.settingsRead)
  const canEditSystem = hasPermission(systemAccess, SYSTEM_PERMISSIONS.settingsWrite)

  const data = useCacheSettingsData({
    accountId,
    projectId,
    canReadSystem,
  })

  return (
    <div className="space-y-8 pb-20">
      {data.actionError && (
        <p role="alert" className="text-[13px] text-[var(--status-danger)]">
          {data.actionError}
        </p>
      )}
      {data.actionNotice && (
        <p role="status" className="text-[13px] text-[var(--status-healthy)]">
          {data.actionNotice}
        </p>
      )}

      <CacheMetricsSection
        metrics={data.metrics}
        windowHours={data.windowHours}
        canManage={canWriteProject}
        busy={data.busy}
        onWindowChange={data.setWindowHours}
        onRefresh={data.refreshAll}
        onRunCleanup={data.runCleanup}
        onPurge={data.runPurge}
      />

      {projectPolicyBlock(controller, canWriteProject)}

      <CacheEntriesSection
        entries={data.entries}
        kindFilter={data.kindFilter}
        pinnedOnly={data.pinnedOnly}
        canManage={canWriteProject}
        busy={data.busy}
        onKindChange={data.setKindFilter}
        onPinnedOnlyChange={data.setPinnedOnly}
        onTogglePin={data.togglePin}
        onDelete={data.removeEntry}
      />

      {canReadSystem && (
        <SystemCacheInfraSection
          resource={data.systemConfig}
          canEditSystem={canEditSystem}
          onSaved={data.refreshAll}
        />
      )}
    </div>
  )
}
