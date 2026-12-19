import { InlineAlert } from "@/shared/ui/InlineAlert"
import { CACHE_CONFLICT_MESSAGE, type SystemCacheController } from "../model/useSystemCacheController"

interface CacheControllerAlertsProps { ctrl: SystemCacheController; loadingText: string; loadErrorText: string }

/** Load, conflict, save-error, and saved-notice messages of one system cache config surface. */
export function CacheControllerAlerts({ ctrl, loadingText, loadErrorText }: CacheControllerAlertsProps) {
  const phase = ctrl.loaded === null ? ctrl.resource.status : "ready"
  return (
    <>
      {ctrl.conflict && <InlineAlert text={CACHE_CONFLICT_MESSAGE} actionLabel="Reload settings" onAction={ctrl.reload} />}
      {ctrl.error !== null && <InlineAlert text={ctrl.error} />}
      {ctrl.notice !== null && <p role="status" className="mb-4 text-[13px] text-[var(--status-healthy)]">{ctrl.notice}</p>}
      {phase === "loading" && <p role="status" className="text-[13px] text-[var(--muted)]">{loadingText}</p>}
      {phase === "error" && <InlineAlert text={loadErrorText} actionLabel="Retry" onAction={ctrl.reload} disabled={ctrl.refreshing} />}
    </>
  )
}
