import { useState } from "react"
import { RefreshCw } from "lucide-react"
import type { ActiveCapability } from "@/domains/models"
import { Button } from "@/shared/ui/button"
import { PageHeader } from "@/shared/ui/PageHeader"
import { SettingsSaveBar } from "@/shared/ui/SettingsSaveBar"
import { MODELS_CONFLICT_MESSAGE, useSystemModelsController, type SystemModelsController } from "../model/useSystemModelsController"
import { CapabilityPanel } from "./CapabilityPanel"
import { CapabilityTabs } from "./CapabilityTabs"
import { PrivateEndpointsPanel } from "./PrivateEndpointsPanel"

const ALERT_CLASS = "mb-4 flex flex-wrap items-center justify-between gap-3 rounded-lg border border-[var(--status-danger)]/30 bg-[var(--elevated)] px-4 py-3 text-[13px] text-[var(--status-danger)]"

function renderAlert(text: string, action?: { label: string; onClick: () => void; disabled?: boolean }) {
  return (
    <div role="alert" className={ALERT_CLASS}>
      <span className="break-words">{text}</span>
      {action && <Button type="button" size="form" variant="outline" disabled={action.disabled} onClick={action.onClick}>{action.label}</Button>}
    </div>
  )
}

function renderStatus(ctrl: SystemModelsController) {
  if (ctrl.loaded === null) {
    if (ctrl.resource.status === "error") return renderAlert("Could not load model settings", { label: "Retry", onClick: ctrl.reload, disabled: ctrl.busy })
    return <p role="status" className="text-[13px] text-[var(--muted)]">Loading model settings…</p>
  }
  return (
    <>
      {ctrl.conflict && renderAlert(MODELS_CONFLICT_MESSAGE, { label: "Reload settings", onClick: ctrl.reload, disabled: ctrl.busy })}
      {ctrl.error !== null && renderAlert(ctrl.error)}
      {ctrl.notice !== null && <p role="status" className="mb-4 text-[13px] text-[var(--status-healthy)]">{ctrl.notice}</p>}
    </>
  )
}

/** Dedicated system-wide model page (`/system/models`, admin-only): embeddings, reranking, and Decisions bindings. */
export function SystemModelsPage() {
  const ctrl = useSystemModelsController()
  const [tab, setTab] = useState<ActiveCapability>("embedding")
  return (
    <div className="flex flex-1 flex-col">
      <PageHeader
        title="Models"
        description="Embedding, reranking, and Decisions models every project uses unless it overrides them"
        actions={<Button type="button" variant="outline" pending={ctrl.refreshing} pendingLabel="Refreshing…" disabled={ctrl.saving} onClick={ctrl.reload} className="gap-1.5"><RefreshCw aria-hidden="true" className="size-3.5" />Refresh</Button>}
      />
      {renderStatus(ctrl)}
      {ctrl.view !== null && (
        <div className="space-y-6 pb-24">
          <CapabilityTabs value={tab} drafts={ctrl.view.drafts} onChange={setTab}>
            <CapabilityPanel ctrl={ctrl} capability={tab} />
          </CapabilityTabs>
          <PrivateEndpointsPanel checked={ctrl.view.allowPrivate} disabled={ctrl.busy} onChange={ctrl.setAllowPrivate} />
        </div>
      )}
      <SettingsSaveBar changeCount={ctrl.view?.changeCount ?? 0} invalidCount={ctrl.view?.invalidCount ?? 0} pending={ctrl.busy} onDiscard={ctrl.discard} onSave={ctrl.save} />
    </div>
  )
}
