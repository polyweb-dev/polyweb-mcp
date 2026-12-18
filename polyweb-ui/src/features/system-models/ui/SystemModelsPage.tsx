import { useState } from "react"
import { RefreshCw } from "lucide-react"
import { CAPABILITY_COPY, bindingSummary, type ActiveCapability } from "@/domains/models"
import { Button } from "@/shared/ui/button"
import { PageHeader } from "@/shared/ui/PageHeader"
import { SettingsSaveBar } from "@/shared/ui/SettingsSaveBar"
import { Switch } from "@/shared/ui/Switch"
import { MODELS_CONFLICT_MESSAGE, useSystemModelsController, type SystemModelsController } from "../model/useSystemModelsController"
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
    if (ctrl.resource.status === "error") return renderAlert("Could not load model settings", { label: "Retry", onClick: ctrl.reload, disabled: ctrl.refreshing })
    return <p role="status" className="text-[13px] text-[var(--muted)]">Loading model settings…</p>
  }
  return (
    <>
      {ctrl.conflict && renderAlert(MODELS_CONFLICT_MESSAGE, { label: "Reload settings", onClick: ctrl.reload })}
      {ctrl.error !== null && renderAlert(ctrl.error)}
      {ctrl.notice !== null && <p role="status" className="mb-4 text-[13px] text-[var(--status-healthy)]">{ctrl.notice}</p>}
    </>
  )
}

function renderCapabilityDraftBody(ctrl: SystemModelsController, capability: ActiveCapability) {
  if (!ctrl.loaded || !ctrl.view) return null
  const draft = ctrl.view.drafts[capability], saved = ctrl.loaded[capability], copy = CAPABILITY_COPY[capability]
  const preset = ctrl.loaded.presets.find((p) => p.id === saved.provider_preset) ?? null
  return (
    <section aria-label={copy.title} className="fs-panel space-y-4 p-5">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div className="space-y-1">
          <h2 className="text-[14px] font-semibold text-[var(--ink)]">{copy.title}</h2>
          <p className="text-[12px] text-[var(--muted)]">{copy.description}</p>
        </div>
        <Switch id={`models-${capability}-enabled`} checked={draft.enabled} disabled={ctrl.busy} onChange={(on) => ctrl.setEnabled(capability, on)} label={draft.enabled ? "Enabled" : "Off"} />
      </div>
      <p className="font-mono text-[12px] text-[var(--ink-secondary)]">{bindingSummary(saved, preset?.label ?? null)}</p>
      {draft.enabled && (
        <div className="space-y-1">
          <label htmlFor={`models-${capability}-model`} className="fs-label">Model ID</label>
          <input
            id={`models-${capability}-model`} type="text" value={draft.model} disabled={ctrl.busy}
            onChange={(e) => ctrl.setDraft(capability, { ...draft, model: e.target.value })}
            className="fs-input font-mono text-[12px]"
          />
        </div>
      )}
    </section>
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
            {renderCapabilityDraftBody(ctrl, tab)}
          </CapabilityTabs>
          <PrivateEndpointsPanel checked={ctrl.view.allowPrivate} disabled={ctrl.busy} onChange={ctrl.setAllowPrivate} />
        </div>
      )}
      <SettingsSaveBar changeCount={ctrl.view?.changeCount ?? 0} invalidCount={ctrl.view?.invalidCount ?? 0} pending={ctrl.busy} onDiscard={ctrl.discard} onSave={ctrl.save} />
    </div>
  )
}
