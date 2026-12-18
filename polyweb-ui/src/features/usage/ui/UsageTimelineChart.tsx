import { useState, type ReactNode } from "react"
import { cn } from "cn"
import { formatPercent } from "@/domains/cache"
import { EmptyState } from "@/shared/ui/EmptyState"
import { bucketLabel, formatMetric, USAGE_METRIC_LABELS, USAGE_METRIC_TONES, type TimelinePoint, type UsageMetric } from "../model/usageDashboard"

const SERIES: Readonly<Record<UsageMetric, readonly [string, string | null]>> = {
  cost: ["Spent", "Saved by cache"], calls: ["Live", "Cached"], credits: ["Credits", null],
}
const CACHED_TONE = "var(--accent-seafoam)"

function niceAxisMax(raw: number, metric: UsageMetric): number {
  if (metric === "cost") {
    if (raw <= 0) return 1
    const exp = 10 ** Math.floor(Math.log10(raw))
    const f = raw / exp
    return (f <= 1 ? 1 : f <= 2 ? 2 : f <= 5 ? 5 : 10) * exp
  }
  const step = raw <= 10 ? 2 : raw <= 20 ? 4 : raw <= 100 ? 10 : 50
  return raw <= 4 ? 4 : Math.ceil(raw / step) * step
}

/** The figures of one column; without cache figures it names only the paid side. */
function pointReadout(p: TimelinePoint, metric: UsageMetric, hourly: boolean, withCache: boolean): string {
  const label = bucketLabel(p.bucketStart, hourly)
  if (metric === "credits") return `${label}: ${formatMetric(p.paid, metric)} credits`
  const paid = `${label}: ${formatMetric(p.paid, metric)} ${metric === "cost" ? "spent" : "live"}`
  if (!withCache) return paid
  if (metric === "cost") return `${paid}, ${formatMetric(p.cached, metric)} saved by cache`
  const total = p.paid + p.cached
  return `${paid}, ${formatMetric(p.cached, metric)} cached (${formatPercent(total > 0 ? p.cached / total : 0)} cached)`
}

function axisTicks(points: readonly TimelinePoint[]): TimelinePoint[] {
  if (points.length <= 1) return [...points]
  const mid = points.length >= 5 ? [points[Math.floor(points.length / 2)]] : []
  return [points[0], ...mid, points[points.length - 1]].filter((p): p is TimelinePoint => p !== undefined)
}

/** A lone column sits centered, so its only tick centers under it. */
const tickJustify = (count: number): string => (count === 1 ? "justify-center" : "justify-between")
const pctHeight = (value: number, axisMax: number): string => `${Math.max(2, (value / axisMax) * 100)}%`
const tipAlign = (index: number, count: number): string =>
  index < count * 0.2 ? "left-0" : index >= count * 0.8 ? "right-0" : "left-1/2 -translate-x-1/2"

interface ChartState {
  axisMax: number; metric: UsageMetric; hourly: boolean; withCache: boolean; count: number
  active: number | null; pinned: number | null; onPin: (index: number) => void
}

function renderColumn(point: TimelinePoint, index: number, chart: ChartState, onSelect: (index: number | null) => void): ReactNode {
  const selected = chart.active === index
  const readout = pointReadout(point, chart.metric, chart.hourly, chart.withCache)
  return (
    <button
      key={`${point.bucketStart}-${index}`} type="button" aria-pressed={chart.pinned === index} aria-label={readout}
      onMouseEnter={() => onSelect(index)} onMouseLeave={() => onSelect(null)}
      onFocus={() => onSelect(index)} onBlur={() => onSelect(null)} onClick={() => chart.onPin(index)}
      className={cn(
        "relative flex h-full min-w-0 flex-1 flex-col justify-end rounded-[3px] transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-[var(--signal)]/60",
        selected ? "z-20 bg-[var(--raised)]/70" : "z-10 hover:bg-[var(--raised)]/40"
      )}
    >
      {selected && (
        <span aria-hidden="true" className={cn("fs-panel pointer-events-none absolute bottom-full mb-1.5 whitespace-nowrap px-2 py-1 text-[11px] text-[var(--text-strong)] shadow-lg tnum", tipAlign(index, chart.count))}>{readout}</span>
      )}
      <span className="mx-auto flex h-full w-full max-w-[28px] flex-col justify-end">
        {point.cached > 0 && <span aria-hidden="true" className="block w-full rounded-t-[2px]" style={{ height: pctHeight(point.cached, chart.axisMax), background: CACHED_TONE }} />}
        {point.paid > 0 && <span aria-hidden="true" className={cn("block w-full", point.cached === 0 && "rounded-t-[2px]")} style={{ height: pctHeight(point.paid, chart.axisMax), background: USAGE_METRIC_TONES[chart.metric] }} />}
        {point.paid + point.cached === 0 && <span aria-hidden="true" className="block h-[2px] w-full bg-[var(--hairline)]" />}
      </span>
    </button>
  )
}

function renderLegend(metric: UsageMetric, withCache: boolean): ReactNode {
  const [paid, series] = SERIES[metric]
  const cached = withCache ? series : null
  return (
    <div className="flex shrink-0 items-center gap-4 text-[12px] text-[var(--muted)]">
      <span className="inline-flex items-center gap-1.5"><span aria-hidden="true" className="size-2 rounded-[2px]" style={{ background: USAGE_METRIC_TONES[metric] }} />{paid}</span>
      {cached !== null && <span className="inline-flex items-center gap-1.5"><span aria-hidden="true" className="size-2 rounded-[2px]" style={{ background: CACHED_TONE }} />{cached}</span>}
    </div>
  )
}

/**
 * Hourly (24h) or daily stacked columns: the metric paid upstream, with what
 * the cache served on top. Without cache figures (`withCache` false) the
 * legend and readouts leave the cache side out instead of reporting zeros.
 */
export function UsageTimelineChart({ points, metric, hourly, withCache }: { points: readonly TimelinePoint[]; metric: UsageMetric; hourly: boolean; withCache: boolean }) {
  const [hovered, setHovered] = useState<number | null>(null)
  const [pinned, setPinned] = useState<number | null>(null)
  const active = hovered ?? pinned
  const maxTotal = points.reduce((max, p) => Math.max(max, p.paid + p.cached), 0)
  const hasActivity = maxTotal > 0
  const axisMax = niceAxisMax(maxTotal, metric)
  const activePoint = active !== null ? (points[active] ?? null) : null
  const chart: ChartState = { axisMax, metric, hourly, withCache, count: points.length, active, pinned, onPin: (i) => setPinned((prev) => (prev === i ? null : i)) }
  const title = `${hourly ? "Hourly" : "Daily"} ${USAGE_METRIC_LABELS[metric].toLowerCase()}`

  return (
    <div className="flex h-full min-w-0 flex-col gap-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <h4 className="text-[13px] font-medium text-[var(--text-strong)]">{title}</h4>
          <p className="mt-0.5 truncate text-[12px] text-[var(--muted)] tnum" aria-live="polite">
            {activePoint !== null ? pointReadout(activePoint, metric, hourly, withCache) : "Point at a column for its figures"}
          </p>
        </div>
        {renderLegend(metric, withCache)}
      </div>
      {!hasActivity ? <EmptyState bare title="No activity in this window" description="Run searches or fetches in this project to fill the timeline" /> : (
        <div className="space-y-2">
          <div className="flex items-stretch gap-2">
            <div className="flex h-48 w-14 shrink-0 flex-col justify-between text-right text-[11px] leading-none text-[var(--muted)] tnum">
              <span>{formatMetric(axisMax, metric)}</span><span>{formatMetric(axisMax / 2, metric)}</span><span>0</span>
            </div>
            <div className={cn("relative flex h-48 min-w-0 flex-1 items-end", points.length > 45 ? "gap-px" : "gap-1")}>
              <div aria-hidden="true" className="pointer-events-none absolute inset-0 flex flex-col justify-between">
                {[0, 1, 2].map((i) => <span key={i} className={i === 2 ? "border-t border-[var(--border-subtle)]" : "border-t border-[var(--hairline)]"} />)}
              </div>
              {points.map((point, idx) => renderColumn(point, idx, chart, setHovered))}
            </div>
          </div>
          <div className={cn("ml-16 flex items-center text-[11px] text-[var(--muted)] tnum", tickJustify(points.length))}>
            {axisTicks(points).map((p, idx) => <span key={`${p.bucketStart}-${idx}`}>{bucketLabel(p.bucketStart, hourly)}</span>)}
          </div>
        </div>
      )}
    </div>
  )
}
