import type { CacheMetricsSnapshot } from "@/domains/cache"
import { formatPercent } from "@/domains/cache"

interface TierItem {
  key: string
  label: string
  detail: string
  color: string
  count: number
}

const TIER_DEFS = [
  { key: "exact", label: "Exact", detail: "L1 exact query cache", color: "var(--accent-seafoam)" },
  { key: "hybrid", label: "Hybrid", detail: "Hybrid dense + BM25 RRF", color: "var(--accent-cyan)" },
  { key: "semantic", label: "Semantic", detail: "L2 dense embedding match", color: "var(--signal)" },
  { key: "bm25", label: "Keyword", detail: "BM25 lexical FTS5 match", color: "var(--muted)" },
  { key: "url", label: "URL", detail: "L3 canonical URL cache", color: "var(--accent-gold)" },
] as const

function buildTiers(metrics: CacheMetricsSnapshot): TierItem[] {
  return [
    ...TIER_DEFS.map((def) => ({ ...def, count: metrics.hitsByTier[def.key] ?? 0 })),
    {
      key: "miss",
      label: "Live",
      detail: "Upstream provider call",
      color: "var(--border-subtle)",
      count: metrics.totalMisses,
    },
  ]
}

/**
 * Unified retrieval breakdown card: stacked layer bar, clean 2-column tabular
 * legend, and plain-English repeat-query head vs. 1-hit tail summary.
 */
export function CacheTierBreakdown({ metrics }: { metrics: CacheMetricsSnapshot }) {
  const items = buildTiers(metrics)
  const total = Math.max(1, items.reduce((acc, item) => acc + item.count, 0))
  const hasTraffic = metrics.totalLookups > 0
  const headPct = Math.round(Math.max(0, Math.min(1, metrics.headHitShare)) * 100)
  const tailPct = Math.round(Math.max(0, Math.min(1, metrics.oneHitTailRatio)) * 100)
  const backendLabel = metrics.activeBackend === "qdrant" ? "Qdrant" : "SQLite"

  return (
    <div className="fs-panel flex h-full flex-col justify-between gap-4 p-4">
      <div className="space-y-3">
        <div className="flex items-start justify-between gap-3">
          <div>
            <h4 className="text-[13px] font-medium text-[var(--text-strong)]">Retrieval breakdown</h4>
            <p className="tnum text-[12px] text-[var(--muted)]">
              {formatPercent(metrics.hitRate)} cached · {metrics.totalHits.toLocaleString("en-US")} hits of{" "}
              {metrics.totalLookups.toLocaleString("en-US")} lookups
              {metrics.totalBypasses > 0 ? ` · ${metrics.totalBypasses} bypassed` : ""}
            </p>
          </div>
          <span className="tnum shrink-0 text-[12px] text-[var(--muted)]">
            {backendLabel} · {metrics.activeRetrievalMode}
          </span>
        </div>

        <div
          className="flex h-2.5 w-full overflow-hidden rounded-full bg-[var(--raised)]"
          role="img"
          aria-label="Lookup breakdown by retrieval layer"
        >
          {hasTraffic &&
            items
              .filter((item) => item.count > 0)
              .map((item) => (
                <div
                  key={item.key}
                  title={`${item.detail}: ${item.count.toLocaleString("en-US")}`}
                  style={{
                    width: `${(item.count / total) * 100}%`,
                    backgroundColor: item.color,
                  }}
                  className="h-full"
                />
              ))}
        </div>

        <dl className="grid grid-cols-2 gap-x-6 gap-y-2 pt-1">
          {items.map((item) => {
            const share = hasTraffic ? Math.round((item.count / total) * 100) : 0
            return (
              <div
                key={item.key}
                title={item.detail}
                className="flex items-center justify-between gap-2 text-[12px]"
              >
                <dt className="flex min-w-0 items-center gap-2 text-[var(--muted)]">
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

      <div className="space-y-2 border-t border-[var(--hairline)] pt-3">
        <div className="flex items-center justify-between text-[12px]">
          <span className="font-medium text-[var(--text-strong)]">Query reuse concentration</span>
          <span className="tnum text-[var(--muted)]">{headPct}% from repeat queries</span>
        </div>
        <div
          className="flex h-2 w-full overflow-hidden rounded-full bg-[var(--raised)]"
          title={`${headPct}% of cache hits came from repeat head queries`}
        >
          <div
            style={{ width: `${headPct}%`, backgroundColor: "var(--accent-seafoam)" }}
            className="h-full transition-all duration-300"
          />
        </div>
        <p className="text-[11px] leading-relaxed text-[var(--muted)]">
          {headPct}% of hits come from repeat queries; {tailPct}% of stored entries have been hit once and remain first in line for eviction.
        </p>
      </div>
    </div>
  )
}
