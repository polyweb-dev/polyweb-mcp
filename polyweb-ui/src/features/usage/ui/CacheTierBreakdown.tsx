import { cn } from "cn"
import { formatBackendLabel, formatPercent, formatRetrievalModeLabel, type CacheMetricsSnapshot } from "@/domains/cache"
import { CacheTierBadge } from "@/shared/ui/CacheTierBadge"

const HIT_TIERS = ["exact", "hybrid", "semantic", "bm25", "url", "upstream"] as const

/** Compact ranked retrieval tier and query reuse list paired beside the hero timeline. */
export function CacheTierBreakdown({ metrics }: { metrics: CacheMetricsSnapshot }) {
  const ranked = [
    ...HIT_TIERS.map((key) => ({ key, count: metrics.hitsByTier[key] ?? 0, isHit: true })),
    { key: "miss", count: metrics.totalMisses, isHit: false },
  ].filter((row) => row.count > 0).sort((a, b) => b.count - a.count)
  const total = Math.max(1, ranked.reduce((sum, row) => sum + row.count, 0))
  const upstreamHits = metrics.upstreamHits ?? (metrics.hitsByTier.upstream ?? 0)
  const localHits = metrics.localHits ?? Math.max(0, metrics.totalHits - upstreamHits)
  const reuseRows: ReadonlyArray<readonly [string, string]> = [
    ["Repeat-query share", formatPercent(metrics.headHitShare, 0)],
    ["Single-hit tail", formatPercent(metrics.oneHitTailRatio, 0)],
    ...(upstreamHits > 0 ? [["Local vs upstream hits", `${localHits.toLocaleString("en-US")} / ${upstreamHits.toLocaleString("en-US")}`] as const] : []),
    ...(metrics.totalBypasses > 0 ? [["Bypassed", metrics.totalBypasses.toLocaleString("en-US")] as const] : []),
  ]

  return (
    <div className="fs-panel flex h-full flex-col justify-between gap-4 p-4">
      <div className="space-y-3">
        <div>
          <h4 className="text-[13px] font-medium text-[var(--text-strong)]">Retrieval tiers</h4>
          <p className="mt-0.5 text-[12px] text-[var(--muted)]">
            {formatBackendLabel(metrics.activeBackend)}, {formatRetrievalModeLabel(metrics.activeRetrievalMode).toLowerCase()} retrieval
          </p>
        </div>
        {ranked.length === 0 ? <p className="py-4 text-[13px] text-[var(--muted)]">No lookups recorded in this window</p> : (
          <ol aria-label="Retrieval tier breakdown" className="space-y-2.5">
            {ranked.map((row) => (
              <li key={row.key} className="space-y-1">
                <div className="flex items-baseline justify-between gap-3 text-[13px]">
                  <CacheTierBadge tier={row.key} variant="value" />
                  <span className="tnum shrink-0 text-[var(--text-strong)]">
                    <span className="sr-only">{", "}</span>
                    {row.count.toLocaleString("en-US")}
                    <span className="sr-only">{` ${row.count === 1 ? "request" : "requests"}, `}</span>
                    <span className="ml-1.5 text-[12px] text-[var(--muted)]">{formatPercent(row.count / total, 0)}</span>
                  </span>
                </div>
                <div aria-hidden="true" className="h-1 w-full rounded-full bg-[var(--raised)]">
                  <span className={cn("block h-full rounded-full", row.isHit ? "bg-[var(--accent-seafoam)]" : "bg-[var(--border-subtle)]")} style={{ width: `${Math.max(2, (row.count / total) * 100)}%` }} />
                </div>
              </li>
            ))}
          </ol>
        )}
      </div>
      <dl className="space-y-1.5 border-t border-[var(--hairline)] pt-3 text-[12px]">
        {reuseRows.map(([label, value]) => (
          <div key={label} className="flex items-baseline justify-between gap-3">
            <dt className="text-[var(--muted)]">{label}</dt>
            <dd className="m-0 text-[var(--text-strong)] tnum">{value}</dd>
          </div>
        ))}
      </dl>
    </div>
  )
}
