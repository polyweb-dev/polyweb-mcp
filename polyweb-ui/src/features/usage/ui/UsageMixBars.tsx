import type { ReactNode } from "react"
import { formatPercent, type CacheMetricsSnapshot } from "@/domains/cache"
import type { UsageSummary } from "@/domains/usage"
import { formatCacheSavingsUsd } from "@/shared/lib/cacheProvenance"
import { Section } from "@/shared/ui/Section"
import { formatMetric } from "../model/usageDashboard"
import { CacheTierBreakdown } from "./CacheTierBreakdown"

interface Segment { label: string; value: number; display: string; tone: string }

const shareWidth = (value: number, total: number): number => (total > 0 ? (value / total) * 100 : 0)
const tierSum = (d: CacheMetricsSnapshot, tiers: readonly string[]): number => tiers.reduce((sum, tier) => sum + (d.hitsByTier[tier] ?? 0), 0)

function renderMix(title: string, segments: readonly Segment[]): ReactNode {
  const total = segments.reduce((sum, s) => sum + s.value, 0)
  return (
    <div className="space-y-2.5">
      <h4 className="text-[13px] font-medium text-[var(--text-strong)]">{title}</h4>
      <div aria-hidden="true" className="flex h-2 w-full gap-0.5 overflow-hidden rounded-full bg-[var(--raised)]">
        {segments.filter((s) => s.value > 0).map((s) => <span key={s.label} className="h-full" style={{ width: `${shareWidth(s.value, total)}%`, background: s.tone }} />)}
      </div>
      <ul aria-label={title} className="flex flex-wrap gap-x-5 gap-y-1.5 text-[12px]">
        {segments.map((s) => (
          <li key={s.label} className="inline-flex items-center gap-1.5 tnum">
            <span aria-hidden="true" className="size-2 rounded-[2px]" style={{ background: s.tone }} />
            <span className="text-[var(--muted)]">{s.label}</span>
            <span className="font-medium text-[var(--text-strong)]">{s.display}</span>
            <span className="text-[var(--muted)]">{formatPercent(total > 0 ? s.value / total : 0, 0)}</span>
          </li>
        ))}
      </ul>
    </div>
  )
}

/**
 * What the window cost against what the cache avoided, and where its calls
 * were answered: the exact (L1) cache, the semantic (L2) cache, or live upstream.
 */
export function UsageMixBars({ summary, cache }: { summary: UsageSummary; cache: CacheMetricsSnapshot | null }) {
  const saved = cache?.estimatedSavingsUsd ?? 0
  const spend: Segment[] = [
    { label: "Paid upstream", value: summary.costUsd, display: formatMetric(summary.costUsd, "cost"), tone: "var(--signal-ink)" },
    { label: "Avoided by cache", value: saved, display: formatCacheSavingsUsd(saved), tone: "var(--accent-seafoam)" },
  ]
  const exact = cache === null ? 0 : tierSum(cache, ["exact", "url"])
  const semantic = cache === null ? 0 : tierSum(cache, ["semantic", "hybrid", "bm25"])
  const traffic: Segment[] = [
    { label: "Exact cache (L1)", value: exact, display: exact.toLocaleString("en-US"), tone: "var(--accent-seafoam)" },
    { label: "Semantic cache (L2)", value: semantic, display: semantic.toLocaleString("en-US"), tone: "var(--accent-cyan)" },
    { label: "Live upstream", value: summary.calls, display: summary.calls.toLocaleString("en-US"), tone: "var(--signal-ink)" },
  ]
  return (
    <Section title="Spend and traffic" description="Paid calls against what the cache answered instead">
      <div className="grid grid-cols-1 items-stretch gap-4 xl:grid-cols-12">
        <div className={cache === null ? "fs-panel space-y-6 p-4 xl:col-span-12" : "fs-panel space-y-6 p-4 xl:col-span-8"}>
          {renderMix("Spend", spend)}
          {renderMix("Traffic", traffic)}
        </div>
        {cache !== null && <div className="xl:col-span-4"><CacheTierBreakdown metrics={cache} /></div>}
      </div>
    </Section>
  )
}
