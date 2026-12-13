import { categoryHint, formatBytes, formatPercent, type CacheCategoryStats } from "@/domains/cache"
import { formatCacheDuration, formatVolatilityLabel } from "@/shared/lib/cacheProvenance"
import { Button } from "@/shared/ui/button"
import { EmptyState } from "@/shared/ui/EmptyState"
import { Section } from "@/shared/ui/Section"
import { renderUsageTable, type UsageColumn } from "./usageTableParts"

const COLUMNS: readonly UsageColumn[] = ["Category", "Entries", "Pinned", "Size", "Hit rate", "Average TTL"].map((label, idx) => (idx === 0 ? { label } : { label, numeric: true }))
const ADMIN_COLUMNS: readonly UsageColumn[] = [...COLUMNS, { label: "Actions", actions: true }]
const ttlLabel = (r: CacheCategoryStats): string => r.avgTtlSeconds > 0 ? formatCacheDuration(r.avgTtlSeconds) : r.category === "realtime" ? "Bypassed" : "—"

/** Volatility category breakdown sharing the overflow-wrapped usage table shell. */
export function CacheVolatilityTable({
  categories, canWrite, onClearCategory,
}: { categories: readonly CacheCategoryStats[]; canWrite: boolean; onClearCategory: (row: CacheCategoryStats) => void }) {
  const isEmpty = categories.every((row) => row.entries === 0 && row.hits === 0)
  return (
    <Section title="Volatility categories" description="Stored entries and hit rate by freshness sensitivity">
      {isEmpty ? (
        <EmptyState title="No stored cache entries yet" description="Entries appear here by volatility category once cached" />
      ) : renderUsageTable({
        label: "Cache volatility categories",
        columns: canWrite ? ADMIN_COLUMNS : COLUMNS,
        rows: categories.map((row) => (
          <tr key={row.category}>
            <td className="min-w-[160px]">
              <div className="font-medium text-[var(--text-strong)]">{formatVolatilityLabel(row.category)}</div>
              <div className="text-[12px] text-[var(--muted)]">{categoryHint(row.category)}</div>
            </td>
            <td className="tnum text-right text-[var(--text-strong)]">{row.entries.toLocaleString("en-US")}</td>
            <td className="tnum text-right text-[var(--muted)]">{row.pinnedEntries.toLocaleString("en-US")}</td>
            <td className="tnum text-right text-[var(--muted)]">{formatBytes(row.payloadBytes)}</td>
            <td className="tnum text-right text-[var(--text-strong)]">{row.hits + row.misses > 0 ? formatPercent(row.hitRate) : "—"}</td>
            <td className="tnum text-right text-[var(--muted)]">{ttlLabel(row)}</td>
            {canWrite && (
              <td className="fs-cell-actions">
                {row.entries > 0 && (
                  <Button type="button" variant="ghost" size="sm" aria-label={`Clear ${formatVolatilityLabel(row.category)} entries`} onClick={() => onClearCategory(row)}>
                    Clear
                  </Button>
                )}
              </td>
            )}
          </tr>
        )),
      })}
    </Section>
  )
}
