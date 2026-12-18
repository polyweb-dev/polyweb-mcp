import { useCallback, useState, type ReactNode } from "react"
import { RefreshCw } from "lucide-react"
import { formatBytes, formatPercent, getProjectCacheMetrics, type CacheMetricsSnapshot } from "@/domains/cache"
import { errorMessage } from "@/shared/api/http"
import { formatCacheSavingsUsd } from "@/shared/lib/cacheProvenance"
import { formatLatency } from "@/shared/lib/formatTime"
import type { UsageWindow } from "@/shared/lib/usageWindow"
import { useScopedResource } from "@/shared/lib/useScopedResource"
import { Button } from "@/shared/ui/button"
import { Checkbox } from "@/shared/ui/Checkbox"
import { ConfirmDialog } from "@/shared/ui/ConfirmDialog"
import { EmptyState } from "@/shared/ui/EmptyState"
import { Section } from "@/shared/ui/Section"
import { SegmentedControl } from "@/shared/ui/SegmentedControl"
import { Stat, type StatProps } from "@/shared/ui/Stat"
import { useCacheEntries, useCachePurgeDialog } from "../model/useCacheEntries"
import { CacheEntriesSection } from "./CacheEntriesSection"
import { CacheTierBreakdown } from "./CacheTierBreakdown"
import { CacheTimelineChart } from "./CacheTimelineChart"
import { CacheVolatilityTable } from "./CacheVolatilityTable"

const WINDOWS: ReadonlyArray<readonly [UsageWindow, number]> = [["24h", 24], ["7d", 168], ["30d", 720]]
const storageStatDetail = (d: CacheMetricsSnapshot): string =>
  d.activeScope === "account" && d.storageEntries === 0 ? "Account-shared scope" : `${formatBytes(d.storageBytes)} of ${formatBytes(d.maxCacheBytes)}`

function buildCacheStats(d: CacheMetricsSnapshot): StatProps[] {
  const hitDetail = d.totalLookups > 0
    ? `${d.totalHits.toLocaleString("en-US")} hits, ${d.totalMisses.toLocaleString("en-US")} live` : "No lookups in this window"
  const calls = `${d.quotaCallsAvoided.toLocaleString("en-US")} upstream ${d.quotaCallsAvoided === 1 ? "call" : "calls"} avoided`
  const speedVal = d.speedupFactor !== null && d.speedupFactor >= 1
    ? `${d.speedupFactor.toFixed(1)}x faster` : d.totalHits > 0 ? formatLatency(d.avgHitLatencyMs) : "—"
  const speedDetail = d.totalHits === 0 ? "Waiting for cache hits"
    : d.avgMissLatencyMs > 0 ? `${formatLatency(d.avgHitLatencyMs)} hit vs ${formatLatency(d.avgMissLatencyMs)} live` : `${formatLatency(d.avgHitLatencyMs)} average hit`
  return [
    { label: "Hit rate", value: d.totalLookups > 0 ? formatPercent(d.hitRate) : "—", detail: hitDetail },
    { label: "Estimated savings", value: <span className={d.estimatedSavingsUsd > 0 ? "text-[var(--accent-seafoam)]" : undefined}>{formatCacheSavingsUsd(d.estimatedSavingsUsd)}</span>, detail: calls },
    { label: "Cache speed", value: speedVal, detail: speedDetail },
    { label: "Stored entries", value: d.storageEntries.toLocaleString("en-US"), detail: storageStatDetail(d) },
  ]
}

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

/** Project Cache analytics and entry explorer tab on `/p/:id/usage?tab=cache`. */
export function ProjectCacheTab({
  accountId, projectId, canReadCache, canWriteCache, initialWindow,
}: { accountId: string; projectId: string; canReadCache: boolean; canWriteCache?: boolean; initialWindow?: string | null }) {
  // `?window=30d` (from the overview's 30-day savings) picks the starting window.
  const [usageWindow, setUsageWindow] = useState<UsageWindow>(() => WINDOWS.find(([label]) => label === initialWindow)?.[0] ?? "24h")
  const windowHours = WINDOWS.find(([label]) => label === usageWindow)?.[1] ?? 24
  const canWrite = Boolean(canWriteCache)
  const load = useCallback((signal: AbortSignal) => getProjectCacheMetrics(projectId, usageWindow, signal), [projectId, usageWindow])
  const metrics = useScopedResource({ scopeKey: `cache-metrics:${accountId}:${projectId}:${usageWindow}`, load, enabled: canReadCache })
  const entriesCtrl = useCacheEntries(accountId, projectId, canReadCache, () => void metrics.reload())
  const purge = useCachePurgeDialog(projectId, (notice, mode) => { entriesCtrl.afterPurge(notice, mode); void metrics.reload() })
  const ready = metrics.status === "ready" ? metrics.data : null

  if (!canReadCache) {
    return <EmptyState title="Cache analytics unavailable" description="Ask a project admin for settings read access to view cache performance" />
  }
  return (
    <div className="space-y-6">
      <Section
        title="Cache performance" description="Hit rate, avoided spend, and lookup activity"
        actions={<>
          <SegmentedControl
            options={WINDOWS.map(([label]) => label)} value={usageWindow} ariaLabel="Cache analytics time window"
            onChange={(label) => setUsageWindow(WINDOWS.find(([l]) => l === label)?.[0] ?? "24h")}
          />
          <Button type="button" size="form" variant="outline" onClick={() => { void metrics.reload(); void entriesCtrl.entries.reload() }}>
            <RefreshCw className="size-3.5" aria-hidden="true" />Refresh
          </Button>
        </>}
      >
        {metrics.status === "loading" && <p role="status" className="text-[13px] text-[var(--muted)]">Loading cache analytics…</p>}
        {metrics.status === "error" && (
          <div className="space-y-3">
            <p role="alert" className="text-[13px] text-[var(--status-danger)]">Cache analytics are unavailable: {errorMessage(metrics.error, "Cache analytics unavailable")}</p>
            <Button type="button" variant="outline" size="form" onClick={() => void metrics.reload()}>Retry</Button>
          </div>
        )}
        {metrics.status === "ready" && (
          <div className="space-y-4">
            <dl className="grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-4">
              {buildCacheStats(metrics.data).map((stat) => <Stat key={stat.label} {...stat} />)}
            </dl>
            <div className="grid grid-cols-1 items-stretch gap-4 xl:grid-cols-12">
              <div className="xl:col-span-8"><CacheTimelineChart key={windowHours} timeline={metrics.data.timeline} windowHours={windowHours} totalHits={metrics.data.totalHits} totalMisses={metrics.data.totalMisses} /></div>
              <div className="xl:col-span-4"><CacheTierBreakdown metrics={metrics.data} /></div>
            </div>
          </div>
        )}
      </Section>
      {ready && <CacheVolatilityTable categories={ready.categories} canWrite={canWrite} onClearCategory={purge.openCategory} />}
      <CacheEntriesSection
        ctrl={entriesCtrl} canWrite={canWrite} activeScope={ready?.activeScope}
        onClearCache={purge.openProject} onDeleteEntry={(entry) => purge.openEntry(entry, entriesCtrl.canStepBack)}
      />
      {renderPurgeDialog(purge, canWrite)}
    </div>
  )
}
