import { RefreshCw } from "lucide-react"
import { Button } from "@/shared/ui/button"
import { PageHeader } from "@/shared/ui/PageHeader"
import { SettingsSaveBar } from "@/shared/ui/SettingsSaveBar"
import { CACHE_CONFLICT_MESSAGE, useSystemCacheController } from "../model/useSystemCacheController"
import { SystemCacheAdvancedPanel } from "./SystemCacheAdvancedPanel"
import { SystemCacheEndpointsPanel } from "./SystemCacheEndpointsPanel"
import { SystemOneTester } from "./SystemOneTester"

const scrollAlert = (el: HTMLElement | null) => { el?.scrollIntoView?.({ behavior: "smooth", block: "nearest" }) }

function renderAlertBanner(text: string, actionLabel: string, onAction: () => void, disabled = false) {
  return (
    <div ref={scrollAlert} role="alert" className="mb-4 scroll-mt-4 flex flex-wrap items-center justify-between gap-3 rounded-lg border border-[var(--status-danger)]/30 bg-[var(--elevated)] px-4 py-3 text-[13px] text-[var(--status-danger)]">
      <span>{text}</span>
      <Button type="button" size="form" variant="outline" disabled={disabled} onClick={onAction}>{actionLabel}</Button>
    </div>
  )
}

/** Dedicated system-wide cache infrastructure page (`/system/cache`, admin-only). */
export function SystemCachePage() {
  const ctrl = useSystemCacheController()
  return (
    <div className="flex flex-1 flex-col">
      <PageHeader
        title="Cache"
        description="Vector storage, embedding, reranker, and volatility classifier infrastructure for all projects"
        actions={<Button type="button" variant="outline" pending={ctrl.refreshing} pendingLabel="Refreshing…" disabled={ctrl.saving} onClick={ctrl.reload} className="gap-1.5"><RefreshCw aria-hidden="true" className="size-3.5" />Refresh</Button>}
      />
      {ctrl.conflict && renderAlertBanner(CACHE_CONFLICT_MESSAGE, "Reload settings", ctrl.reload)}
      {ctrl.error !== null && <p ref={scrollAlert} role="alert" className="mb-4 scroll-mt-4 rounded-lg border border-[var(--status-danger)]/30 bg-[var(--elevated)] px-4 py-3 text-[13px] text-[var(--status-danger)]">{ctrl.error}</p>}
      {ctrl.notice !== null && <p role="status" className="mb-4 text-[13px] text-[var(--status-healthy)]">{ctrl.notice}</p>}
      {ctrl.resource.status === "loading" && ctrl.loaded === null && <p role="status" className="text-[13px] text-[var(--muted)]">Loading cache infrastructure…</p>}
      {ctrl.resource.status === "error" && ctrl.loaded === null && renderAlertBanner("Could not load cache infrastructure settings", "Retry", ctrl.reload, ctrl.refreshing)}
      {ctrl.loaded !== null && ctrl.current !== null && (
        <div className="space-y-6 pb-24">
          <div key={ctrl.generation}><SystemCacheEndpointsPanel ctrl={ctrl} /></div>
          <SystemOneTester key={`classify-${ctrl.refreshGen}`} backend={ctrl.current.classifier_backend} disabled={ctrl.busy} />
          <SystemCacheAdvancedPanel key={`advanced-${ctrl.refreshGen}`} ctrl={ctrl} />
        </div>
      )}
      <SettingsSaveBar changeCount={ctrl.changeCount} invalidCount={ctrl.invalidCount} pending={ctrl.busy} onDiscard={ctrl.discard} onSave={ctrl.save} />
    </div>
  )
}
