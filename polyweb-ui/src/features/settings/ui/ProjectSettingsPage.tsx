import { useMemo, useState } from "react"
import { useSearchParams } from "react-router"
import {
  PROJECT_PERMISSIONS,
  hasPermission,
  useProjectScope,
  useProjects,
} from "@/domains/projects"
import type { PermissionAccess } from "@/domains/projects"
import { Button } from "@/shared/ui/button"
import { PageHeader } from "@/shared/ui/PageHeader"
import { PillTabs } from "@/shared/ui/PillTabs"
import { PillTabsList } from "@/shared/ui/PillTabsList"
import { PillTabsPanel } from "@/shared/ui/PillTabsPanel"
import { SETTINGS_CONFLICT } from "../model/useProjectSettingsController"
import type { ProjectSettingsController } from "../model/useProjectSettingsController"
import { useSettingsPageControllers } from "../model/useSettingsPageControllers"
import { VISIBLE_SECTIONS } from "../model/visibleSections"
import { CopySettingsDialog } from "./CopySettingsDialog"
import { ProjectCachePolicySection } from "./ProjectCachePolicySection"
import { SerperIntentSection } from "./SerperIntentSection"
import { SettingsSaveBar } from "@/shared/ui/SettingsSaveBar"
import { SettingsSection } from "./SettingsSection"

const READ_ONLY_NOTE = "Ask a project admin to change this"
const NOTE_CLASS = "text-[13px] text-[var(--muted)]"

const SETTINGS_TABS = [
  { value: "trace", label: "Trace policy" },
  { value: "routing", label: "Search routing" },
  { value: "caching", label: "Caching" },
] as const

type SettingsTab = (typeof SETTINGS_TABS)[number]["value"]

function resolveTab(raw: string | null): SettingsTab {
  return SETTINGS_TABS.find((tab) => tab.value === raw)?.value ?? "trace"
}

/** The loaded sections, or the loading or failure note in their place. */
function settingsBody(controller: ProjectSettingsController, canWrite: boolean, tab: SettingsTab) {
  const { settings } = controller
  return (
    <>
      {settings.status === "loading" && <p role="status" className={NOTE_CLASS}>Loading settings…</p>}
      {settings.status === "error" && <p role="alert" className={NOTE_CLASS}>The settings could not be loaded.</p>}
      {settings.status === "ready" && tab === "caching" && (
        <ProjectCachePolicySection fields={settings.data.fields} editable={canWrite} controller={controller} />
      )}
      {settings.status === "ready" && tab === "trace" && (
        <div className="space-y-8 pb-20">
          {VISIBLE_SECTIONS.map((section) => (
            <SettingsSection
              key={section.id}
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

/** Write, copy and vault-key rights; copying and key changes also need `settings.write`. */
function settingsPermissions(access: PermissionAccess | null) {
  const canWrite = hasPermission(access, PROJECT_PERMISSIONS.settingsWrite)
  return {
    canWrite,
    canCopy: canWrite && hasPermission(access, PROJECT_PERMISSIONS.settingsCopy),
    canManageKey: canWrite && hasPermission(access, PROJECT_PERMISSIONS.credentialsManagePrivate),
  }
}

/** The page-level conflict, failure and saved notes of the Trace and Caching save bar. */
function renderPageStatus(controller: ProjectSettingsController) {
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

/**
 * Settings of one project (`settings.read`, gated by the shell).
 *
 * Keeps Trace policy as the default tab, Serper search intent routing on the
 * Search routing tab (`?tab=routing`) and project-scoped cache policy on the
 * Caching tab (`?tab=caching`). Fields are editable only with `settings.write`
 * and where the system allows an override; one save bar writes every Trace and
 * Caching change at once. Search routing writes through its own revision-bound
 * endpoint, so it keeps its own save point. Copy needs `settings.copy` and
 * `settings.write`.
 */
export function ProjectSettingsPage({ accountId }: { accountId: string }) {
  const { projectId, accessState } = useProjectScope()
  const { projects } = useProjects()
  const [searchParams, setSearchParams] = useSearchParams()
  const activeTab = resolveTab(searchParams.get("tab"))
  const { canWrite, canCopy, canManageKey } = settingsPermissions(accessState.status === "ready" ? accessState.data : null)
  const { controller, intent, onCopied } = useSettingsPageControllers({ accountId, projectId, canManageKey })
  const [copying, setCopying] = useState(false)
  const sources = useMemo(() => projects.filter((project) => project.id !== projectId), [projects, projectId])
  const copyTarget = useMemo(() => ({ projectId, onApplied: onCopied }), [projectId, onCopied])

  const handleTabChange = (next: string) => {
    const resolved = resolveTab(next)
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
        description={<>Trace capture, search routing, and caching policy for this project{!canWrite && <span className="block">{READ_ONLY_NOTE}</span>}</>}
        {...(canCopy
          ? {
              actions: (
                <Button size="sm" variant="outline" onClick={() => setCopying(true)}>
                  Copy from another project
                </Button>
              ),
            }
          : {})}
      />

      {renderPageStatus(controller)}

      <PillTabs options={SETTINGS_TABS} ariaLabel="Project settings sections" idPrefix="project-settings" value={activeTab} onValueChange={handleTabChange} className="gap-6">
        <PillTabsList />
        <PillTabsPanel value="trace">{settingsBody(controller, canWrite, "trace")}</PillTabsPanel>
        <PillTabsPanel value="routing">
          <SerperIntentSection intent={intent} canWrite={canWrite} canManageKey={canManageKey} />
        </PillTabsPanel>
        <PillTabsPanel value="caching">{settingsBody(controller, canWrite, "caching")}</PillTabsPanel>
      </PillTabs>

      {canWrite && activeTab !== "routing" && (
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
