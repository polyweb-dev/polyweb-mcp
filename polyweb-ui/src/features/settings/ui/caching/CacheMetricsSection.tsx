import type { ReactNode } from "react"
import { RefreshCw } from "lucide-react"
import { formatBytes, formatPercent, formatUsdSavings } from "@/domains/cache"
import type { CacheMetricsSnapshot, CachePurgeOptions } from "@/domains/cache"
import { formatLatency } from "@/shared/lib/formatTime"
import type { ScopedResourceState } from "@/shared/lib/useScopedResource"
import { Button } from "@/shared/ui/button"
import { Section } from "@/shared/ui/Section"
import { SegmentedControl } from "@/shared/ui/SegmentedControl"
import type { CacheWindowHours } from "../../model/useCacheSettingsData"
import { CacheCategoryMatrix } from "./CacheCategoryMatrix"
import { CacheHitGauge } from "./CacheHitGauge"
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
  onRunCleanup: () => Promise<unknown>
  onPurge: (options?: CachePurgeOptions) => Promise<unknown>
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

function kpiStrip(data: CacheMetricsSnapshot): ReactNode {
  const speedup =
    data.speedupFactor !== null && data.speedupFactor > 0
      ? `${data.speedupFactor.toFixed(1)}× faster`
      : formatLatency(data.avgPassthroughMs)
  const storagePct = Math.min(
    100,
    Math.round((data.storageBytes / Math.max(1, data.maxCacheBytes)) * 100)
  )
  return (
    <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
      {kpiCard(
        "Hit rate",
        formatPercent(data.hitRate),
        `${data.totalHits.toLocaleString("en-US")} hits · ${data.totalMisses.toLocaleString("en-US")} misses`
      )}
      {kpiCard(
        "Estimated savings",
        <span className="text-[var(--status-healthy)]">{formatUsdSavings(data.estimatedSavingsUsd)}</span>,
        `${data.quotaCallsAvoided.toLocaleString("en-US")} upstream calls avoided`
      )}
      {kpiCard(
        "Cache speedup",
        speedup,
        `Pass-through avg ${data.avgPassthroughMs.toFixed(1)} ms`
      )}
      {kpiCard(
        "Storage used",
        formatBytes(data.storageBytes),
        `${data.storageEntries.toLocaleString("en-US")} entries (${storagePct}% of ${formatBytes(data.maxCacheBytes)})`
      )}
    </div>
  )
}

/**
 * Top observability studio for the Caching settings tab: KPI cards, hit-rate arc gauge,
 * tier breakdown, time-series activity chart, and category persistence matrix.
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
          <div className="grid grid-cols-1 gap-4 lg:grid-cols-12">
            <div className="space-y-4 lg:col-span-5">
              <CacheHitGauge metrics={metrics.data} />
              <CacheTierBreakdown metrics={metrics.data} />
            </div>
            <div className="lg:col-span-7">
              <CacheTimelineChart timeline={metrics.data.timeline} windowHours={windowHours} />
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
