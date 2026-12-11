import type { CacheTimeBucket, HotQueryStat } from "@/domains/cache"
import { categoryLabel } from "@/domains/cache"

const WIDTH = 520
const HEIGHT = 152
const PAD_LEFT = 32
const PAD_RIGHT = 12
const PAD_TOP = 10
const PAD_BOTTOM = 22
const PLOT_W = WIDTH - PAD_LEFT - PAD_RIGHT
const PLOT_H = HEIGHT - PAD_TOP - PAD_BOTTOM

function bucketTotals(bucket: CacheTimeBucket) {
  const exactAndUrl = bucket.exactHits + bucket.urlHits
  const semanticAndHybrid = bucket.semanticHits + bucket.hybridHits + bucket.bm25Hits
  const total = exactAndUrl + semanticAndHybrid + bucket.misses
  return { exactAndUrl, semanticAndHybrid, misses: bucket.misses, total }
}

function niceAxisCeiling(rawMax: number): number {
  if (rawMax <= 4) return 4
  const step = rawMax <= 20 ? 5 : rawMax <= 100 ? 10 : 50
  return Math.ceil(rawMax / step) * step
}

function formatAxisLabel(iso: string, windowHours: number): string {
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return ""
  if (windowHours <= 24) {
    return date.toLocaleTimeString("en-US", { hour: "numeric", hour12: true })
  }
  return date.toLocaleDateString("en-US", { month: "short", day: "numeric" })
}

function renderBars(buckets: readonly CacheTimeBucket[], axisMax: number) {
  const slotW = PLOT_W / Math.max(1, buckets.length)
  const barW = Math.max(4, Math.min(24, slotW * 0.6))

  return buckets.map((bucket, idx) => {
    const { exactAndUrl, semanticAndHybrid, misses, total } = bucketTotals(bucket)
    const x = PAD_LEFT + idx * slotW + (slotW - barW) / 2
    const scale = PLOT_H / axisMax
    const missH = misses * scale
    const semH = semanticAndHybrid * scale
    const exactH = exactAndUrl * scale
    const yExact = PAD_TOP + PLOT_H - exactH
    const ySem = yExact - semH
    const yMiss = ySem - missH
    const tip = `${bucket.bucketStart}: ${exactAndUrl} Exact/URL, ${semanticAndHybrid} Semantic/Hybrid, ${misses} Live`

    return (
      <g key={`${bucket.bucketStart}-${idx}`}>
        <title>{tip}</title>
        {exactH > 0 && (
          <rect x={x} y={yExact} width={barW} height={exactH} rx={1.5} fill="var(--accent-seafoam)" />
        )}
        {semH > 0 && (
          <rect x={x} y={ySem} width={barW} height={semH} rx={1.5} fill="var(--accent-cyan)" />
        )}
        {missH > 0 && (
          <rect x={x} y={yMiss} width={barW} height={missH} rx={1.5} fill="var(--border-subtle)" />
        )}
        {total === 0 && (
          <rect x={x} y={PAD_TOP + PLOT_H - 1} width={barW} height={1} fill="var(--hairline)" />
        )}
      </g>
    )
  })
}

function topReusedList(hotQueries: readonly HotQueryStat[]) {
  if (hotQueries.length === 0) return null
  return (
    <div className="space-y-1.5 border-t border-[var(--hairline)] pt-3">
      <p className="text-[12px] font-medium text-[var(--text-strong)]">Top reused queries</p>
      <ul className="space-y-1">
        {hotQueries.slice(0, 3).map((item, idx) => (
          <li
            key={`${item.queryPreview}-${idx}`}
            className="flex items-center justify-between gap-3 text-[12px]"
          >
            <span className="mono min-w-0 truncate text-[var(--text)]" title={item.queryPreview}>
              {item.queryPreview}
            </span>
            <span className="tnum shrink-0 text-[var(--muted)]">
              {item.hitCount} {item.hitCount === 1 ? "hit" : "hits"} · {categoryLabel(item.category)}
            </span>
          </li>
        ))}
      </ul>
    </div>
  )
}

/**
 * Responsive stacked SVG timeline plotting exact/URL hits, semantic/hybrid hits,
 * and live calls across the active window, paired with top reused queries.
 */
export function CacheTimelineChart({
  timeline,
  windowHours,
  hotQueries = [],
}: {
  timeline: readonly CacheTimeBucket[]
  windowHours: number
  hotQueries?: readonly HotQueryStat[]
}) {
  const rawMax = Math.max(0, ...timeline.map((bucket) => bucketTotals(bucket).total))
  const axisMax = niceAxisCeiling(rawMax)
  const yTicks = [0, Math.round(axisMax / 2), axisMax]
  const firstLabel = timeline[0] ? formatAxisLabel(timeline[0].bucketStart, windowHours) : ""
  const lastBucket = timeline.length > 1 ? timeline[timeline.length - 1] : undefined
  const lastLabel = lastBucket ? formatAxisLabel(lastBucket.bucketStart, windowHours) : ""

  return (
    <div className="fs-panel flex h-full flex-col justify-between gap-3 p-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h4 className="text-[13px] font-medium text-[var(--text-strong)]">Cache activity over time</h4>
          <p className="text-[12px] text-[var(--muted)]">Cached responses against live provider calls</p>
        </div>
        <div className="flex items-center gap-3 text-[11px] text-[var(--muted)]">
          <span className="inline-flex items-center gap-1">
            <span className="size-2 rounded-full" style={{ backgroundColor: "var(--accent-seafoam)" }} />
            Exact / URL
          </span>
          <span className="inline-flex items-center gap-1">
            <span className="size-2 rounded-full" style={{ backgroundColor: "var(--accent-cyan)" }} />
            Semantic / Hybrid
          </span>
          <span className="inline-flex items-center gap-1">
            <span className="size-2 rounded-full" style={{ backgroundColor: "var(--border-subtle)" }} />
            Live
          </span>
        </div>
      </div>

      {timeline.length === 0 || rawMax === 0 ? (
        <div className="flex min-h-[152px] flex-1 items-center justify-center rounded border border-dashed border-[var(--border-subtle)] text-[12px] text-[var(--muted)]">
          No cache lookups recorded in this window yet
        </div>
      ) : (
        <svg
          viewBox={`0 0 ${WIDTH} ${HEIGHT}`}
          className="h-[168px] w-full"
          role="img"
          aria-label="Cache hits and misses over time"
        >
          {yTicks.map((tick) => {
            const y = PAD_TOP + PLOT_H - (tick / axisMax) * PLOT_H
            return (
              <g key={tick}>
                <line x1={PAD_LEFT} x2={WIDTH - PAD_RIGHT} y1={y} y2={y} stroke="var(--hairline)" strokeWidth="1" />
                <text x={PAD_LEFT - 6} y={y + 3} textAnchor="end" className="tnum fill-[var(--muted)] text-[10px]">
                  {tick}
                </text>
              </g>
            )
          })}
          {renderBars(timeline, axisMax)}
          {firstLabel && (
            <text x={PAD_LEFT} y={HEIGHT - 4} className="fill-[var(--muted)] text-[10px]">
              {firstLabel}
            </text>
          )}
          {lastLabel && (
            <text x={WIDTH - PAD_RIGHT} y={HEIGHT - 4} textAnchor="end" className="fill-[var(--muted)] text-[10px]">
              {lastLabel}
            </text>
          )}
        </svg>
      )}

      {topReusedList(hotQueries)}
    </div>
  )
}
