import { useMemo, useState } from "react"
import { LoadingRows } from "@/shared/ui/LoadingRows"
import { useSearchParams } from "react-router"
import {
  PROJECT_PERMISSIONS,
  SYSTEM_PERMISSIONS,
  hasPermission,
  useProjectScope,
  useProjects,
} from "@/domains/projects"
import { Button } from "@/shared/ui/button"
import { PageHeader } from "@/shared/ui/PageHeader"
import { PillTabs } from "@/shared/ui/PillTabs"
import { PillTabsList } from "@/shared/ui/PillTabsList"
import { PillTabsPanel } from "@/shared/ui/PillTabsPanel"
import {
  SETTINGS_CONFLICT,
  useProjectSettingsController,
} from "../model/useProjectSettingsController"
import type { ProjectSettingsController } from "../model/useProjectSettingsController"
import { VISIBLE_SECTIONS } from "../model/visibleSections"
import { CopySettingsDialog } from "./CopySettingsDialog"
import { ProjectModelsSection } from "./ProjectModelsSection"
import { ProjectCachePolicySection } from "./ProjectCachePolicySection"
import { ProjectScrapeCreatorsSection } from "./ProjectScrapeCreatorsSection"
import { SettingsSaveBar } from "@/shared/ui/SettingsSaveBar"
import { SettingsSection } from "./SettingsSection"

const READ_ONLY_NOTE = "Ask a project admin to change this"
const NOTE_CLASS = "text-[13px] text-[var(--muted)]"

const BASE_SETTINGS_TABS = [
  { value: "trace", label: "Trace policy" },
  { value: "caching", label: "Caching" },
] as const

const ADMIN_SETTINGS_TABS = [
  ...BASE_SETTINGS_TABS,
  { value: "scrapecreators", label: "ScrapeCreators" },
] as const

type SettingsTab = (typeof ADMIN_SETTINGS_TABS)[number]["value"]

function resolveTab(raw: string | null, canWrite: boolean): SettingsTab {
  if (raw === "caching") return "caching"
  if (raw === "scrapecreators" && canWrite) return "scrapecreators"
  return "trace"
}

type Access = Parameters<typeof hasPermission>[0]

/**
 * Write, copy, private-key, and preset-catalog permissions; all need `settings.write`. The model preset
 * catalog lives on the system models config (`system.settings.read`); without it only a custom endpoint is offered.
 */
function resolvePermissions(access: Access, systemAccess: Access) {
  const canWrite = hasPermission(access, PROJECT_PERMISSIONS.settingsWrite)
  return {
    canWrite,
    canCopy: canWrite && hasPermission(access, PROJECT_PERMISSIONS.settingsCopy),
    canManageKeys: canWrite && hasPermission(access, PROJECT_PERMISSIONS.credentialsManagePrivate),
    canReadPresets: canWrite && hasPermission(systemAccess, SYSTEM_PERMISSIONS.settingsRead),
  }
}

interface PageAccess { accountId: string; projectId: string; canWrite: boolean; canManageKeys: boolean; canReadPresets: boolean }

/** The loaded sections, or the loading or failure note in their place. */
function settingsBody(controller: ProjectSettingsController, access: PageAccess, tab: SettingsTab) {
  const { settings } = controller
  const { canWrite } = access
  return (
    <>
      {settings.status === "loading" && <LoadingRows label="Loading settings…" rows={3} />}
      {settings.status === "error" && <p role="alert" className={NOTE_CLASS}>The settings could not be loaded.</p>}
      {settings.status === "ready" && tab === "caching" && (
        <div className="space-y-8 pb-24">
          <ProjectCachePolicySection fields={settings.data.fields} editable={canWrite} controller={controller} />
          <ProjectModelsSection
            {...access} settingsRevision={settings.data.projectRevision} onSaved={controller.adoptRevision}
          />
        </div>
      )}
      {settings.status === "ready" && tab === "scrapecreators" && canWrite && (
        <div className="space-y-8 pb-24">
          <ProjectScrapeCreatorsSection fields={settings.data.fields} controller={controller} />
        </div>
      )}
      {settings.status === "ready" && tab === "trace" && (
        <div className="space-y-8 pb-20">
          {VISIBLE_SECTIONS.map((section) => (
            <SettingsSection
              key={section}
              section={section}
              fields={settings.data.fields}
              editable={canWrite}
              controller={controller}
            />
          ))}
        </div>
      )}
    </>
  )
}

function settingsAlerts(controller: ProjectSettingsController) {
  return (
    <>
      {controller.conflict && (
        <div role="alert" className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-[var(--status-danger)]/30 bg-[var(--elevated)] px-4 py-3 text-[13px] text-[var(--status-danger)]">
          <span>{SETTINGS_CONFLICT}</span>
          <Button size="form" variant="outline" onClick={controller.reload}>Reload settings</Button>
        </div>
      )}
      {controller.message !== null && <p role="alert" className="text-[13px] text-[var(--status-danger)]">{controller.message}</p>}
      {controller.notice !== null && <p role="status" className="text-[13px] text-[var(--text)]">{controller.notice}</p>}
    </>
  )
}

function copyButtonProps(canCopy: boolean, onCopy: () => void) {
  return canCopy
    ? {
        actions: (
          <Button size="sm" variant="outline" onClick={onCopy}>
            Copy from another project
          </Button>
        ),
      }
    : {}
}

/**
 * Settings of one project (`settings.read`, gated by the shell).
 *
 * Keeps Trace policy as the default tab and exposes project-scoped cache policy
 * on the Caching tab (`?tab=caching`). Fields are editable only with
 * `settings.write` and where the system allows an override; one save bar writes
 * every change at once. Copy needs `settings.copy` and `settings.write`.
 */
export function ProjectSettingsPage({ accountId }: { accountId: string }) {
  const { projectId, accessState } = useProjectScope()
  const { projects, systemAccess } = useProjects()
  const [searchParams, setSearchParams] = useSearchParams()
  const { canWrite, canCopy, canManageKeys, canReadPresets } = resolvePermissions(accessState.status === "ready" ? accessState.data : null, systemAccess)
  const activeTab = resolveTab(searchParams.get("tab"), canWrite)
  const tabs = canWrite ? ADMIN_SETTINGS_TABS : BASE_SETTINGS_TABS
  const pageAccess: PageAccess = { accountId, projectId, canWrite, canManageKeys, canReadPresets }
  const controller = useProjectSettingsController({ accountId, projectId })
  const [copying, setCopying] = useState(false)
  const sources = useMemo(() => projects.filter((project) => project.id !== projectId), [projects, projectId])
  const copyTarget = useMemo(() => ({ projectId, onApplied: controller.replace }), [projectId, controller.replace])

  const handleTabChange = (next: string) => {
    const resolved = resolveTab(next, canWrite)
    setSearchParams((previous) => {
      const params = new URLSearchParams(previous)
      if (resolved === "trace") params.delete("tab")
      else params.set("tab", resolved)
      return params
    }, { replace: true })
  }

  return (
    <section className="flex flex-1 flex-col space-y-6">
      <PageHeader
        title="General"
        description={<>Trace capture and caching policy for this project{!canWrite && <span className="block">{READ_ONLY_NOTE}</span>}</>}
        {...copyButtonProps(canCopy, () => setCopying(true))}
      />

      {settingsAlerts(controller)}

      <PillTabs options={tabs} ariaLabel="Project settings sections" idPrefix="project-settings" value={activeTab} onValueChange={handleTabChange} className="gap-6">
        <PillTabsList />
        <PillTabsPanel value="trace">{settingsBody(controller, pageAccess, "trace")}</PillTabsPanel>
        <PillTabsPanel value="caching">{settingsBody(controller, pageAccess, "caching")}</PillTabsPanel>
        {canWrite && (
          <PillTabsPanel value="scrapecreators">{settingsBody(controller, pageAccess, "scrapecreators")}</PillTabsPanel>
        )}
      </PillTabs>

      {canWrite && (
        <SettingsSaveBar
          changeCount={controller.changeCount}
          invalidCount={controller.invalidCount}
          pending={controller.pending}
          onDiscard={controller.discard}
          onSave={() => void controller.save()}
        />
      )}

      {canCopy && (
        <CopySettingsDialog open={copying} target={copyTarget} sources={sources} onClose={() => setCopying(false)} />
      )}
    </section>
  )
}
