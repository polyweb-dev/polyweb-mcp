import type { CacheMetricsSnapshot } from "@/domains/cache"

interface TierItem {
  key: string
  label: string
  color: string
  count: number
}

const TIER_DEFS = [
  { key: "exact", label: "L1 exact", color: "var(--status-healthy)" },
  { key: "hybrid", label: "Hybrid RRF", color: "var(--accent-seafoam)" },
  { key: "semantic", label: "L2 semantic", color: "var(--accent-cyan)" },
  { key: "bm25", label: "BM25 lexical", color: "var(--signal)" },
  { key: "url", label: "L3 URL", color: "var(--accent-gold)" },
] as const

function buildTiers(metrics: CacheMetricsSnapshot): TierItem[] {
  return [
    ...TIER_DEFS.map((def) => ({
      ...def,
      count: metrics.hitsByTier[def.key] ?? 0,
    })),
    { key: "miss", label: "Live miss", color: "var(--border-subtle)", count: metrics.totalMisses },
  ]
}

/**
 * Proportional tier-funnel bar + compact legend showing how lookups resolve across
 * L1 exact, hybrid, semantic, BM25, L3 URL, and live misses.
 */
export function CacheTierBreakdown({ metrics }: { metrics: CacheMetricsSnapshot }) {
  const items = buildTiers(metrics)
  const total = Math.max(1, items.reduce((acc, item) => acc + item.count, 0))
  const hasTraffic = metrics.totalLookups > 0

  return (
    <div className="fs-panel space-y-3 p-4">
      <div className="flex items-center justify-between gap-2">
        <h4 className="text-[13px] font-medium text-[var(--text-strong)]">Lookup resolution funnel</h4>
        <span className="tnum text-[12px] text-[var(--muted)]">
          {metrics.activeBackend === "qdrant" ? "Qdrant" : "SQLite"} · {metrics.activeRetrievalMode}
        </span>
      </div>

      <div
        className="flex h-2.5 w-full overflow-hidden rounded-full bg-[var(--raised)]"
        role="img"
        aria-label="Lookup resolution breakdown by cache tier"
      >
        {hasTraffic &&
          items
            .filter((item) => item.count > 0)
            .map((item) => (
              <div
                key={item.key}
                title={`${item.label}: ${item.count.toLocaleString("en-US")}`}
                style={{
                  width: `${(item.count / total) * 100}%`,
                  backgroundColor: item.color,
                }}
                className="h-full"
              />
            ))}
      </div>

      <dl className="grid grid-cols-2 gap-x-4 gap-y-1.5 sm:grid-cols-3">
        {items.map((item) => {
          const share = hasTraffic ? Math.round((item.count / total) * 100) : 0
          return (
            <div key={item.key} className="flex items-center justify-between gap-2 text-[12px]">
              <dt className="flex min-w-0 items-center gap-1.5 text-[var(--muted)]">
                <span
                  aria-hidden="true"
                  className="size-2 shrink-0 rounded-full"
                  style={{ backgroundColor: item.color }}
                />
                <span className="truncate">{item.label}</span>
              </dt>
              <dd className="tnum shrink-0 text-[var(--text-strong)]">
                {item.count.toLocaleString("en-US")}{" "}
                <span className="text-[var(--muted)]">({share}%)</span>
              </dd>
            </div>
          )
        })}
      </dl>
    </div>
  )
}
