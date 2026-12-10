import type { CacheMetricsSnapshot } from "@/domains/cache"
import { formatPercent } from "@/domains/cache"

const RADIUS = 54
const CIRCUMFERENCE = Math.PI * RADIUS

function gaugeStrokeColor(hitRate: number): string {
  if (hitRate >= 0.4) return "var(--accent-seafoam)"
  if (hitRate >= 0.15) return "var(--accent-cyan)"
  return "var(--signal)"
}

/**
 * Semi-circular SVG arc gauge for overall cache hit rate paired with the
 * DSG head-vs-1-hit-tail distribution bar.
 */
export function CacheHitGauge({ metrics }: { metrics: CacheMetricsSnapshot }) {
  const clamped = Math.max(0, Math.min(1, metrics.hitRate))
  const dashOffset = CIRCUMFERENCE * (1 - clamped)
  const headPct = Math.round(Math.max(0, Math.min(1, metrics.headHitShare)) * 100)
  const tailPct = Math.round(Math.max(0, Math.min(1, metrics.oneHitTailRatio)) * 100)

  return (
    <div className="fs-panel flex flex-col justify-between gap-4 p-4">
      <div className="flex items-start justify-between gap-3">
        <div>
          <h4 className="text-[13px] font-medium text-[var(--text-strong)]">Cache hit rate</h4>
          <p className="text-[12px] text-[var(--muted)]">
            {metrics.totalHits.toLocaleString("en-US")} hits of{" "}
            {metrics.totalLookups.toLocaleString("en-US")} lookups
          </p>
        </div>
        <span className="tnum text-[12px] text-[var(--muted)]">
          {metrics.totalBypasses.toLocaleString("en-US")} bypassed
        </span>
      </div>

      <div className="flex flex-col items-center py-1">
        <svg
          viewBox="0 0 140 82"
          className="h-[104px] w-[180px]"
          role="img"
          aria-label={`Cache hit rate ${formatPercent(metrics.hitRate)}`}
        >
          <path
            d="M 16 70 A 54 54 0 0 1 124 70"
            fill="none"
            stroke="var(--raised)"
            strokeWidth="10"
            strokeLinecap="round"
          />
          <path
            d="M 16 70 A 54 54 0 0 1 124 70"
            fill="none"
            stroke={gaugeStrokeColor(clamped)}
            strokeWidth="10"
            strokeLinecap="round"
            strokeDasharray={CIRCUMFERENCE}
            strokeDashoffset={dashOffset}
            className="transition-all duration-300 motion-reduce:transition-none"
          />
          <text
            x="70"
            y="58"
            textAnchor="middle"
            className="tnum fill-[var(--text-strong)] text-[22px] font-semibold"
          >
            {formatPercent(metrics.hitRate)}
          </text>
          <text
            x="70"
            y="74"
            textAnchor="middle"
            className="fill-[var(--muted)] text-[10px]"
          >
            served from cache
          </text>
        </svg>
      </div>

      <div className="space-y-1.5 border-t border-[var(--hairline)] pt-3">
        <div className="flex items-center justify-between text-[12px]">
          <span className="text-[var(--muted)]">Head reuse vs. 1-hit tail</span>
          <span className="tnum text-[var(--text-strong)]">
            {headPct}% head · {tailPct}% 1-hit
          </span>
        </div>
        <div
          className="flex h-2 w-full overflow-hidden rounded-full bg-[var(--raised)]"
          title="Repeat-query head share versus single-use tail entries"
        >
          <div
            style={{ width: `${headPct}%`, backgroundColor: "var(--accent-seafoam)" }}
            className="h-full transition-all duration-300"
          />
          <div
            style={{ width: `${Math.max(0, 100 - headPct)}%`, backgroundColor: "var(--border-subtle)" }}
            className="h-full"
          />
        </div>
        <p className="text-[11px] text-[var(--muted)]">
          Higher head share means repeat queries carry most hits; low-value 1-hit entries stay first in line for eviction.
        </p>
      </div>
    </div>
  )
}
