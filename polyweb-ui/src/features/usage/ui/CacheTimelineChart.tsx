import { useState, type ReactNode } from "react"
import { cn } from "cn"
import { formatPercent, type CacheTimeBucket, type CacheWindowHours } from "@/domains/cache"
import { formatCacheSavingsUsd } from "@/shared/lib/cacheProvenance"
import { EmptyState } from "@/shared/ui/EmptyState"

function niceAxisMax(raw: number): number {
  const step = raw <= 10 ? 2 : raw <= 20 ? 4 : raw <= 100 ? 10 : 50
  return raw <= 4 ? 4 : Math.ceil(raw / step) * step
}

function axisLabel(iso: string, windowHours: CacheWindowHours): string {
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return ""
  return windowHours <= 24 ? date.toLocaleTimeString("en-US", { hour: "numeric", hour12: true }) : date.toLocaleDateString("en-US", { month: "short", day: "numeric" })
}

function bucketReadout(b: CacheTimeBucket, windowHours: CacheWindowHours): string {
  const total = b.hits + b.misses
  const rate = total > 0 ? formatPercent(b.hits / total) : "0.0%"
  const label = axisLabel(b.bucketStart, windowHours) || b.bucketStart
  const savings = b.savingsUsd > 0 ? `, ${formatCacheSavingsUsd(b.savingsUsd)} saved` : ""
  return `${label}: ${b.hits.toLocaleString("en-US")} cached, ${b.misses.toLocaleString("en-US")} live (${rate}${savings})`
}

function axisTicks(timeline: readonly CacheTimeBucket[]): CacheTimeBucket[] {
  if (timeline.length <= 1) return [...timeline]
  const mid = timeline.length >= 5 ? [timeline[Math.floor(timeline.length / 2)]] : []
  return [timeline[0], ...mid, timeline[timeline.length - 1]].filter((b): b is CacheTimeBucket => b !== undefined)
}

const pctHeight = (value: number, axisMax: number): string => `${Math.max(2, (value / axisMax) * 100)}%`

function renderColumn(
  bucket: CacheTimeBucket, index: number,
  chart: { axisMax: number; single: boolean; active: number | null; pinned: number | null; windowHours: CacheWindowHours; onPin: (index: number) => void },
  onSelect: (index: number | null) => void
): ReactNode {
  const selected = chart.active === index
  return (
    <button
      key={`${bucket.bucketStart}-${index}`} type="button" aria-pressed={chart.pinned === index}
      aria-label={bucketReadout(bucket, chart.windowHours)}
      onMouseEnter={() => onSelect(index)} onMouseLeave={() => onSelect(null)}
      onFocus={() => onSelect(index)} onBlur={() => onSelect(null)} onClick={() => chart.onPin(index)}
      className={cn(
        "relative z-10 flex h-full flex-col justify-end rounded-[4px] px-0.5 transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-[var(--signal)]/60",
        chart.single ? "w-14" : "min-w-0 flex-1", selected ? "bg-[var(--raised)]/70" : "hover:bg-[var(--raised)]/40"
      )}
    >
      <span className="mx-auto flex h-full w-full max-w-[28px] flex-col justify-end">
        {bucket.misses > 0 && <span aria-hidden="true" className="block w-full rounded-t-[2px] bg-[var(--border-subtle)]" style={{ height: pctHeight(bucket.misses, chart.axisMax) }} />}
        {bucket.hits > 0 && <span aria-hidden="true" className={cn("block w-full bg-[var(--accent-seafoam)]", bucket.misses === 0 && "rounded-t-[2px]")} style={{ height: pctHeight(bucket.hits, chart.axisMax) }} />}
        {bucket.hits + bucket.misses === 0 && <span aria-hidden="true" className="block h-[2px] w-full bg-[var(--hairline)]" />}
      </span>
    </button>
  )
}

/** Hero interactive timeline comparing cached hits (seafoam) against live calls. */
export function CacheTimelineChart({
  timeline, windowHours, totalHits, totalMisses,
}: { timeline: readonly CacheTimeBucket[]; windowHours: CacheWindowHours; totalHits: number; totalMisses: number }) {
  const [hovered, setHovered] = useState<number | null>(null)
  const [pinned, setPinned] = useState<number | null>(null)
  const active = hovered ?? pinned
  const onPin = (idx: number) => setPinned((prev) => (prev === idx ? null : idx))
  const maxTotal = timeline.reduce((max, b) => Math.max(max, b.hits + b.misses), 0)
  const hasActivity = timeline.length > 0 && maxTotal > 0
  const axisMax = niceAxisMax(maxTotal)
  const single = timeline.length === 1
  const activeBucket = active !== null ? (timeline[active] ?? null) : null
  const readout = !hasActivity ? "Cached responses against live provider calls"
    : activeBucket !== null ? bucketReadout(activeBucket, windowHours)
      : `${totalHits.toLocaleString("en-US")} cached, ${totalMisses.toLocaleString("en-US")} live`

  return (
    <div className="fs-panel flex h-full flex-col justify-between gap-4 p-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <h4 className="text-[13px] font-medium text-[var(--text-strong)]">Activity over time</h4>
          <p className="mt-0.5 text-[12px] text-[var(--muted)] tnum" aria-live="polite">{readout}</p>
        </div>
        <div className="flex shrink-0 items-center gap-4 text-[12px] text-[var(--muted)]">
          <span className="inline-flex items-center gap-1.5"><span aria-hidden="true" className="size-2 rounded-[2px] bg-[var(--accent-seafoam)]" />Cached</span>
          <span className="inline-flex items-center gap-1.5"><span aria-hidden="true" className="size-2 rounded-[2px] bg-[var(--border-subtle)]" />Live</span>
        </div>
      </div>
      {!hasActivity ? <EmptyState bare title="No cache lookups in this window" description="Run searches or fetches in this project to record cache activity" /> : (
        <div className="space-y-2">
          <div className="flex items-stretch gap-2">
            <div className="flex h-44 w-8 shrink-0 flex-col justify-between text-right text-[11px] leading-none text-[var(--muted)] tnum">
              <span>{axisMax}</span><span>{axisMax / 2}</span><span>0</span>
            </div>
            <div className={cn("relative flex h-44 min-w-0 flex-1 items-end", single ? "justify-center" : "gap-1")}>
              <div aria-hidden="true" className="pointer-events-none absolute inset-0 flex flex-col justify-between">
                {[0, 1, 2].map((i) => <span key={i} className={i === 2 ? "border-t border-[var(--border-subtle)]" : "border-t border-[var(--hairline)]"} />)}
              </div>
              {timeline.map((bucket, idx) => renderColumn(bucket, idx, { axisMax, single, active, pinned, windowHours, onPin }, setHovered))}
            </div>
          </div>
          <div className={cn("ml-10 flex items-center text-[11px] text-[var(--muted)] tnum", single ? "justify-center" : "justify-between")}>
            {axisTicks(timeline).map((b, idx) => <span key={`${b.bucketStart}-${idx}`}>{axisLabel(b.bucketStart, windowHours)}</span>)}
          </div>
        </div>
      )}
    </div>
  )
}
