import { RefreshCw } from "lucide-react"
import { Button } from "@/shared/ui/button"
import { PageHeader } from "@/shared/ui/PageHeader"
import { SettingsSaveBar } from "@/shared/ui/SettingsSaveBar"
import { useSystemCacheController } from "../model/useSystemCacheController"
import { CacheControllerAlerts } from "./CacheControllerAlerts"
import { SystemModelPanels } from "./SystemModelPanels"
import { SystemOneTester } from "./SystemOneTester"

/** System-wide shared model capabilities (`/system/models`, admin-only): embedding, reranker, and volatility classifier. */
export function SystemModelsPage() {
  const ctrl = useSystemCacheController("Model settings saved")
  return (
    <div className="flex flex-1 flex-col">
      <PageHeader
        title="Models"
        description="Shared embedding, reranker, and classifier models that power semantic caching and upcoming AI features for all projects"
        actions={<Button type="button" variant="outline" pending={ctrl.refreshing} pendingLabel="Refreshing…" disabled={ctrl.saving} onClick={ctrl.reload} className="gap-1.5"><RefreshCw aria-hidden="true" className="size-3.5" />Refresh</Button>}
      />
      <CacheControllerAlerts ctrl={ctrl} loadingText="Loading models…" loadErrorText="Could not load model settings" />
      {ctrl.loaded !== null && ctrl.current !== null && (
        <div className="space-y-6 pb-24">
          <div key={ctrl.generation}><SystemModelPanels ctrl={ctrl} /></div>
          <SystemOneTester key={`classify-${ctrl.refreshGen}`} backend={ctrl.current.classifier_backend} disabled={ctrl.busy} />
        </div>
      )}
      <SettingsSaveBar changeCount={ctrl.changeCount} invalidCount={ctrl.invalidCount} pending={ctrl.busy} onDiscard={ctrl.discard} onSave={ctrl.save} />
    </div>
  )
}
