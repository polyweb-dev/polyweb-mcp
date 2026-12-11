import type { ReactNode } from "react"
import { RefreshCw } from "lucide-react"
import { formatBytes, formatPercent, formatUsdSavings } from "@/domains/cache"
import type { CacheMetricsSnapshot, CachePurgeOptions } from "@/domains/cache"
import { formatLatency } from "@/shared/lib/formatTime"
import type { ScopedResourceState } from "@/shared/lib/useScopedResource"
import { Button } from "@/shared/ui/button"
import { Section } from "@/shared/ui/Section"
import { SegmentedControl } from "@/shared/ui/SegmentedControl"
import type { CacheMutationOutcome, CacheWindowHours } from "../../model/useCacheSettingsData"
import { CacheCategoryMatrix } from "./CacheCategoryMatrix"
import { CacheTierBreakdown } from "./CacheTierBreakdown"
import { CacheTimelineChart } from "./CacheTimelineChart"

const WINDOW_LABELS: Record<CacheWindowHours, string> = {
  24: "24h",
  168: "7d",
  720: "30d",
}

const LABEL_TO_HOURS: Record<string, CacheWindowHours> = {
  "24h": 24,
  "7d": 168,
  "30d": 720,
}

export interface CacheMetricsSectionProps {
  metrics: ScopedResourceState<CacheMetricsSnapshot>
  windowHours: CacheWindowHours
  canManage: boolean
  busy: boolean
  onWindowChange: (hours: CacheWindowHours) => void
  onRefresh: () => void
  onRunCleanup: () => Promise<CacheMutationOutcome<unknown>>
  onPurge: (options?: CachePurgeOptions) => Promise<CacheMutationOutcome<unknown>>
}

function kpiCard(label: string, value: ReactNode, detail: ReactNode): ReactNode {
  return (
    <div className="fs-panel space-y-1 p-4">
      <p className="text-[12px] text-[var(--muted)]">{label}</p>
      <p className="tnum text-[20px] font-semibold leading-tight text-[var(--text-strong)]">
        {value}
      </p>
      <p className="tnum text-[12px] text-[var(--muted)]">{detail}</p>
    </div>
  )
}

function formatStorageShare(usedBytes: number, maxBytes: number): string {
  if (usedBytes === 0) return "0%"
  const pct = (usedBytes / Math.max(1, maxBytes)) * 100
  return pct < 0.1 ? "<0.1%" : `${pct.toFixed(1)}%`
}

function kpiStrip(data: CacheMetricsSnapshot): ReactNode {
  const speedup =
    data.speedupFactor !== null && data.speedupFactor > 0
      ? `${data.speedupFactor.toFixed(1)}× faster`
      : formatLatency(data.avgPassthroughMs)
  const missBaseline =
    data.avgMissLatencyMs > 0 ? `vs. ${Math.round(data.avgMissLatencyMs)} ms live` : "pass-through"
  const storageShare = formatStorageShare(data.storageBytes, data.maxCacheBytes)

  return (
    <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
      {kpiCard(
        "Hit rate",
        formatPercent(data.hitRate),
        `${data.totalHits.toLocaleString("en-US")} hits · ${data.totalMisses.toLocaleString("en-US")} live`
      )}
      {kpiCard(
        "Estimated savings",
        <span className="text-[var(--accent-seafoam)]">{formatUsdSavings(data.estimatedSavingsUsd)}</span>,
        `${data.quotaCallsAvoided.toLocaleString("en-US")} upstream calls avoided`
      )}
      {kpiCard(
        "Cache speedup",
        speedup,
        `${missBaseline} · ${data.avgPassthroughMs.toFixed(1)} ms avg`
      )}
      {kpiCard(
        "Storage used",
        formatBytes(data.storageBytes),
        `${data.storageEntries.toLocaleString("en-US")} entries (${storageShare} of ${formatBytes(data.maxCacheBytes)})`
      )}
    </div>
  )
}

/**
 * Top observability studio for the Caching settings tab: KPI cards, balanced
 * retrieval breakdown + time-series activity cards, and category cleanup matrix.
 */
export function CacheMetricsSection({
  metrics,
  windowHours,
  canManage,
  busy,
  onWindowChange,
  onRefresh,
  onRunCleanup,
  onPurge,
}: CacheMetricsSectionProps) {
  return (
    <Section
      title="Cache performance"
      description="Hit rate, avoided provider spend, pass-through speed, and volatility category distribution"
      actions={
        <div className="flex items-center gap-2">
          <SegmentedControl
            options={["24h", "7d", "30d"]}
            value={WINDOW_LABELS[windowHours]}
            onChange={(label) => onWindowChange(LABEL_TO_HOURS[label] ?? 24)}
            ariaLabel="Cache metrics time window"
          />
          <Button type="button" size="sm" variant="outline" onClick={onRefresh}>
            <RefreshCw className="size-3.5" aria-hidden="true" />
            Refresh
          </Button>
        </div>
      }
    >
      {metrics.status === "loading" && (
        <p role="status" className="text-[13px] text-[var(--muted)]">
          Loading cache metrics…
        </p>
      )}
      {metrics.status === "error" && (
        <p role="alert" className="text-[13px] text-[var(--status-danger)]">
          Could not load cache metrics.
        </p>
      )}
      {metrics.status === "ready" && (
        <div className="space-y-4">
          {kpiStrip(metrics.data)}
          <div className="grid grid-cols-1 items-stretch gap-4 lg:grid-cols-12">
            <div className="lg:col-span-5">
              <CacheTierBreakdown metrics={metrics.data} />
            </div>
            <div className="lg:col-span-7">
              <CacheTimelineChart
                timeline={metrics.data.timeline}
                windowHours={windowHours}
                hotQueries={metrics.data.hotQueries}
              />
            </div>
          </div>
          <CacheCategoryMatrix
            categories={metrics.data.categories}
            canManage={canManage}
            busy={busy}
            onRunCleanup={onRunCleanup}
            onPurge={onPurge}
          />
        </div>
      )}
    </Section>
  )
}
