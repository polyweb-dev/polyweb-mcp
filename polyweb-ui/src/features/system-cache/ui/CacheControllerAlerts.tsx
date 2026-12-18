import { Button } from "@/shared/ui/button"
import { CACHE_CONFLICT_MESSAGE, type SystemCacheController } from "../model/useSystemCacheController"

const scrollAlert = (el: HTMLElement | null) => { el?.scrollIntoView?.({ behavior: "smooth", block: "nearest" }) }

function renderAlertBanner(text: string, actionLabel: string, onAction: () => void, disabled = false) {
  return (
    <div ref={scrollAlert} role="alert" className="mb-4 scroll-mt-4 flex flex-wrap items-center justify-between gap-3 rounded-lg border border-[var(--status-danger)]/30 bg-[var(--elevated)] px-4 py-3 text-[13px] text-[var(--status-danger)]">
      <span>{text}</span>
      <Button type="button" size="form" variant="outline" disabled={disabled} onClick={onAction}>{actionLabel}</Button>
    </div>
  )
}

interface CacheControllerAlertsProps { ctrl: SystemCacheController; loadingText: string; loadErrorText: string }

/** Load, conflict, save-error, and saved-notice messages of one system cache config surface. */
export function CacheControllerAlerts({ ctrl, loadingText, loadErrorText }: CacheControllerAlertsProps) {
  const phase = ctrl.loaded === null ? ctrl.resource.status : "ready"
  return (
    <>
      {ctrl.conflict && renderAlertBanner(CACHE_CONFLICT_MESSAGE, "Reload settings", ctrl.reload)}
      {ctrl.error !== null && <p ref={scrollAlert} role="alert" className="mb-4 scroll-mt-4 rounded-lg border border-[var(--status-danger)]/30 bg-[var(--elevated)] px-4 py-3 text-[13px] text-[var(--status-danger)]">{ctrl.error}</p>}
      {ctrl.notice !== null && <p role="status" className="mb-4 text-[13px] text-[var(--status-healthy)]">{ctrl.notice}</p>}
      {phase === "loading" && <p role="status" className="text-[13px] text-[var(--muted)]">{loadingText}</p>}
      {phase === "error" && renderAlertBanner(loadErrorText, "Retry", ctrl.reload, ctrl.refreshing)}
    </>
  )
}
