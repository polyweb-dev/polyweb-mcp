import { useMemo, useState } from "react"
import { useSearchParams } from "react-router"
import {
  PROJECT_PERMISSIONS,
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
import { CacheSettingsPanel } from "./caching/CacheSettingsPanel"
import { CopySettingsDialog } from "./CopySettingsDialog"
import { SettingsSaveBar } from "./SettingsSaveBar"
import { SettingsSection } from "./SettingsSection"

const READ_ONLY_NOTE = "Ask a project admin to change this"
const NOTE_CLASS = "text-[13px] text-[var(--muted)]"

const SETTINGS_TABS = [
  { value: "trace", label: "Trace policy" },
  { value: "caching", label: "Caching" },
] as const

type SettingsTab = (typeof SETTINGS_TABS)[number]["value"]

function resolveTab(raw: string | null): SettingsTab {
  return raw === "caching" ? "caching" : "trace"
}

/** The loaded sections, or the loading or failure note in their place. */
function settingsBody(controller: ProjectSettingsController, canWrite: boolean) {
  const { settings } = controller
  return (
    <>
      {settings.status === "loading" && <p role="status" className={NOTE_CLASS}>Loading settings…</p>}
      {settings.status === "error" && <p role="alert" className={NOTE_CLASS}>The settings could not be loaded.</p>}
      {settings.status === "ready" && (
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

/**
 * Settings of one project (`settings.read`, gated by the shell).
 *
 * Exposes Trace policy (default) and Caching (hit-rate analytics, TTL & semantic
 * thresholds, cached entry inspection, and system cache infrastructure) under
 * one project settings surface.
 */
export function ProjectSettingsPage({ accountId }: { accountId: string }) {
  const { projectId, accessState } = useProjectScope()
  const { projects } = useProjects()
  const [searchParams, setSearchParams] = useSearchParams()
  const activeTab = resolveTab(searchParams.get("tab"))
  const access = accessState.status === "ready" ? accessState.data : null
  const canWrite = hasPermission(access, PROJECT_PERMISSIONS.settingsWrite)
  const canCopy = canWrite && hasPermission(access, PROJECT_PERMISSIONS.settingsCopy)
  const controller = useProjectSettingsController({ accountId, projectId })
  const [copying, setCopying] = useState(false)
  const sources = useMemo(() => projects.filter((project) => project.id !== projectId), [projects, projectId])
  const copyTarget = useMemo(() => ({ projectId, onApplied: controller.replace }), [projectId, controller.replace])

  const handleTabChange = (next: string) => {
    const resolved = resolveTab(next)
    const params = new URLSearchParams(searchParams)
    if (resolved === "trace") {
      params.delete("tab")
    } else {
      params.set("tab", resolved)
    }
    setSearchParams(params, { replace: true })
  }

  return (
    <section className="flex flex-1 flex-col space-y-6">
      <PageHeader
        title="Settings"
        description={
          <>
            Trace retention and tiered caching controls for this project
            {!canWrite && <> · <span>{READ_ONLY_NOTE}</span></>}
          </>
        }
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

      {controller.conflict && (
        <div role="alert" className="flex items-center gap-3 text-[13px] text-[var(--status-danger)]">
          <span>{SETTINGS_CONFLICT}</span>
          <Button size="form" variant="outline" onClick={controller.reload}>Reload settings</Button>
        </div>
      )}
      {controller.message !== null && <p role="alert" className="text-[13px] text-[var(--status-danger)]">{controller.message}</p>}
      {controller.notice !== null && <p role="status" className="text-[13px] text-[var(--text)]">{controller.notice}</p>}

      <PillTabs
        options={SETTINGS_TABS}
        ariaLabel="Project settings sections"
        idPrefix="project-settings"
        value={activeTab}
        onValueChange={handleTabChange}
        className="space-y-6"
      >
        <PillTabsList />
        <PillTabsPanel value="trace">
          {settingsBody(controller, canWrite)}
        </PillTabsPanel>
        <PillTabsPanel value="caching">
          <CacheSettingsPanel
            accountId={accountId}
            projectId={projectId}
            canWriteProject={canWrite}
            controller={controller}
          />
        </PillTabsPanel>
      </PillTabs>

      <SettingsSaveBar
        changeCount={controller.changeCount}
        invalidCount={controller.invalidCount}
        pending={controller.pending}
        onDiscard={controller.discard}
        onSave={() => void controller.save()}
      />

      {canCopy && (
        <CopySettingsDialog open={copying} target={copyTarget} sources={sources} onClose={() => setCopying(false)} />
      )}
    </section>
  )
}
