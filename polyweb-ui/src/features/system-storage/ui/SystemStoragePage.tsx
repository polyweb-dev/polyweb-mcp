import { useState, type ReactNode } from "react"
import { RefreshCw } from "lucide-react"
import { Button } from "@/shared/ui/button"
import { InlineAlert } from "@/shared/ui/InlineAlert"
import { PageHeader } from "@/shared/ui/PageHeader"
import { PillTabs } from "@/shared/ui/PillTabs"
import { PillTabsList } from "@/shared/ui/PillTabsList"
import { PillTabsPanel } from "@/shared/ui/PillTabsPanel"
import { SettingsSaveBar } from "@/shared/ui/SettingsSaveBar"
import { PILLAR_TABS } from "../model/storageCatalog"
import { STORAGE_CONFLICT_MESSAGE, useSystemStorageController } from "../model/useSystemStorageController"
import { OtelStoragePanel } from "./OtelStoragePanel"
import { SqlStoragePanel } from "./SqlStoragePanel"
import { StorageMigrationNotice } from "./StorageMigrationNotice"
import { VectorStoragePanel } from "./VectorStoragePanel"

interface SystemStoragePageProps {
  /** The cache retrieval policy and capacity section, composed by the app below the storage pillars; it reloads when `reloadToken` changes. */
  renderCachePolicy?: (reloadToken: number) => ReactNode
  modelsPath: string
}

/** Dedicated system-wide storage page (`/system/storage`, admin-only): SQL database, vector store with cache policy, and OTel export. */
export function SystemStoragePage({ renderCachePolicy, modelsPath }: SystemStoragePageProps) {
  const ctrl = useSystemStorageController()
  const [tab, setTab] = useState<string>("sql")
  const { current, loaded } = ctrl
  const phase = loaded === null ? ctrl.resource.status : "ready"
  // Saving with a broken field on a hidden tab brings that tab forward, so the highlighted field is on screen.
  const save = () => { if (ctrl.invalidPillar !== null) setTab(ctrl.invalidPillar); ctrl.save() }
  return (
    <div className="flex flex-1 flex-col">
      <PageHeader
        title="Storage"
        description="Where Polyweb keeps relational data, cache vectors and retrieval policy, and request traces for all projects"
        actions={<Button type="button" variant="outline" pending={ctrl.refreshing} pendingLabel="Refreshing…" disabled={ctrl.saving} onClick={ctrl.refresh} className="gap-1.5"><RefreshCw aria-hidden="true" className="size-3.5" />Refresh</Button>}
      />
      <StorageMigrationNotice modelsPath={modelsPath} />
      {ctrl.conflict && <InlineAlert text={STORAGE_CONFLICT_MESSAGE} actionLabel="Reload settings" onAction={ctrl.reload} disabled={ctrl.refreshing} />}
      {ctrl.error !== null && <InlineAlert text={ctrl.error} />}
      {ctrl.notice !== null && <p role="status" className="mb-4 text-[13px] text-[var(--status-healthy)]">{ctrl.notice}</p>}
      {phase === "loading" && <p role="status" className="text-[13px] text-[var(--muted)]">Loading storage settings…</p>}
      {phase === "error" && <InlineAlert text="Could not load storage settings" actionLabel="Retry" onAction={ctrl.reload} disabled={ctrl.refreshing} />}
      {loaded !== null && current !== null && (
        <div className="space-y-6 pb-4">
          <PillTabs options={PILLAR_TABS} ariaLabel="Storage pillars" idPrefix="system-storage" value={tab} onValueChange={setTab} className="gap-6">
            <PillTabsList />
            <PillTabsPanel value="sql"><SqlStoragePanel ctrl={ctrl} draft={current.sql} view={loaded.sql} /></PillTabsPanel>
            <PillTabsPanel value="vector"><VectorStoragePanel ctrl={ctrl} draft={current.vector} view={loaded.vector} /></PillTabsPanel>
            <PillTabsPanel value="otel"><OtelStoragePanel ctrl={ctrl} draft={current.otel} view={loaded.otel} /></PillTabsPanel>
          </PillTabs>
          <SettingsSaveBar changeCount={ctrl.changeCount} invalidCount={ctrl.invalidCount} pending={ctrl.busy} onDiscard={ctrl.discard} onSave={save} />
          {/* Outside the tabs so a policy draft survives a tab switch; only Refresh or a saved vector store reloads it. */}
          {renderCachePolicy?.(ctrl.cacheReloadToken)}
        </div>
      )}
    </div>
  )
}
