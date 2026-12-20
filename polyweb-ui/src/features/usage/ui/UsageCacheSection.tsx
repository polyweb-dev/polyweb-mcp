import type { ReactNode } from "react"
import { formatBytes, type CacheMetricsSnapshot } from "@/domains/cache"
import { errorMessage } from "@/shared/api/http"
import type { ScopedResource } from "@/shared/lib/useScopedResource"
import { Button } from "@/shared/ui/button"
import { Checkbox } from "@/shared/ui/Checkbox"
import { ConfirmDialog } from "@/shared/ui/ConfirmDialog"
import { EmptyState } from "@/shared/ui/EmptyState"
import { useCachePurgeDialog, type useCacheEntries } from "../model/useCacheEntries"
import { CacheEntriesSection } from "./CacheEntriesSection"
import { CacheVolatilityTable } from "./CacheVolatilityTable"

const storageLine = (d: CacheMetricsSnapshot): string =>
  d.activeScope === "account" && d.storageEntries === 0 ? "account-shared scope" : `${formatBytes(d.storageBytes)} of ${formatBytes(d.maxCacheBytes)} used`

/** Anchor of the cache block; a pre-dashboard `?tab=cache` link scrolls here. */
export const USAGE_CACHE_ANCHOR = "usage-cache"

function renderPurgeDialog(purge: ReturnType<typeof useCachePurgeDialog>, canWrite: boolean): ReactNode {
  if (!canWrite) return null
  const { target } = purge
  const body = target && (
    <div className="space-y-3">
      <p>{target.message}</p>
      {target.pinnedHint !== null && <Checkbox checked={purge.includePinned} disabled={purge.pending} onChange={purge.setIncludePinned} label="Include pinned entries" description={target.pinnedHint} />}
    </div>
  )
  return <ConfirmDialog open={target !== null} title={target?.title ?? ""} confirmLabel={target?.confirmLabel ?? ""} pending={purge.pending} error={purge.error} onClose={purge.close} onConfirm={() => void purge.confirm()} message={body} />
}

/** Cache operations below the dashboard: volatility categories and the entry explorer with pin, delete, sweep and clear. */
export function UsageCacheSection({
  projectId, metrics, entriesCtrl, canReadCache, canWriteCache,
}: {
  projectId: string
  metrics: ScopedResource<CacheMetricsSnapshot>
  entriesCtrl: ReturnType<typeof useCacheEntries>
  canReadCache: boolean
  canWriteCache?: boolean
}) {
  const canWrite = Boolean(canWriteCache)
  const purge = useCachePurgeDialog(projectId, (notice, mode) => { entriesCtrl.afterPurge(notice, mode); void metrics.reload() })
  const ready = metrics.status === "ready" ? metrics.data : null

  if (!canReadCache) {
    return <div id={USAGE_CACHE_ANCHOR}><EmptyState title="Cache analytics unavailable" description="Ask a project admin for settings read access to view cache performance" /></div>
  }
  return (
    <div id={USAGE_CACHE_ANCHOR} className="scroll-mt-6 space-y-6">
      {metrics.status === "error" && (
        <div className="space-y-3">
          <p role="alert" className="text-[13px] text-[var(--status-danger)]">Cache analytics are unavailable: {errorMessage(metrics.error, "Cache analytics unavailable")}</p>
          <Button type="button" variant="outline" size="form" onClick={() => void metrics.reload()}>Retry</Button>
        </div>
      )}
      {ready && <CacheVolatilityTable categories={ready.categories} storage={storageLine(ready)} canWrite={canWrite} onClearCategory={purge.openCategory} />}
      <CacheEntriesSection
        projectId={projectId} ctrl={entriesCtrl} canWrite={canWrite} activeScope={ready?.activeScope}
        onClearCache={purge.openProject} onDeleteEntry={(entry) => purge.openEntry(entry, entriesCtrl.canStepBack)}
      />
      {renderPurgeDialog(purge, canWrite)}
    </div>
  )
}
