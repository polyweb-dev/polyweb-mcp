import { useState } from "react"
import {
  categoryLabel,
  categoryTone,
  formatBytes,
  formatDurationSeconds,
  formatPercent,
} from "@/domains/cache"
import type { CacheCategoryStats, CachePurgeOptions, CacheVolatilityTier } from "@/domains/cache"
import { Button } from "@/shared/ui/button"
import { ConfirmDialog } from "@/shared/ui/ConfirmDialog"
import { Tag } from "@/shared/ui/Tag"

export interface CacheCategoryMatrixProps {
  categories: readonly CacheCategoryStats[]
  canManage: boolean
  busy: boolean
  onRunCleanup: () => Promise<unknown>
  onPurge: (options?: CachePurgeOptions) => Promise<unknown>
}

interface PendingAction {
  title: string
  message: string
  confirmLabel: string
  options: CachePurgeOptions
}

const CATEGORY_HINTS: Record<CacheVolatilityTier, string> = {
  evergreen: "Docs, specs, reference answers — long TTL",
  semi_static: "Benchmarks, comparisons, guides — medium TTL",
  dynamic: "Current events, release notes — short TTL",
  realtime: "Live prices, scores, weather — bypassed by default",
}

function categoryRow(options: {
  row: CacheCategoryStats
  canManage: boolean
  busy: boolean
  onRequestClear: (action: PendingAction) => void
}) {
  const { row, canManage, busy, onRequestClear } = options
  const label = categoryLabel(row.category)
  return (
    <tr key={row.category}>
      <td>
        <div className="flex flex-col gap-0.5">
          <div className="flex items-center gap-2">
            <Tag tone={categoryTone(row.category)}>{label}</Tag>
          </div>
          <span className="text-[11px] text-[var(--muted)]">{CATEGORY_HINTS[row.category] ?? ""}</span>
        </div>
      </td>
      <td className="tnum text-right text-[var(--text-strong)]">{row.entries.toLocaleString("en-US")}</td>
      <td className="tnum text-right text-[var(--muted)]">{row.pinnedEntries.toLocaleString("en-US")}</td>
      <td className="tnum text-right text-[var(--muted)]">{formatBytes(row.payloadBytes)}</td>
      <td className="tnum text-right text-[var(--text-strong)]">
        {row.hits + row.misses > 0 ? formatPercent(row.hitRate) : "—"}
      </td>
      <td className="tnum text-right text-[var(--muted)]">{formatDurationSeconds(row.avgTtlSeconds)}</td>
      {canManage && (
        <td className="text-right">
          <Button
            type="button"
            size="sm"
            variant="ghost"
            disabled={busy || row.entries === 0}
            onClick={() =>
              onRequestClear({
                title: `Clear ${label} entries`,
                message: `Remove unpinned cached entries classified as ${label}? Pinned entries stay intact.`,
                confirmLabel: "Clear category",
                options: { category: row.category, includePinned: false },
              })
            }
          >
            Clear
          </Button>
        </td>
      )}
    </tr>
  )
}

/**
 * Volatility category breakdown with per-category clear buttons, expired-entry sweep,
 * and confirmed project cache purge.
 */
export function CacheCategoryMatrix({
  categories,
  canManage,
  busy,
  onRunCleanup,
  onPurge,
}: CacheCategoryMatrixProps) {
  const [pending, setPending] = useState<PendingAction | null>(null)

  const confirmPurge = async () => {
    if (!pending) return
    await onPurge(pending.options)
    setPending(null)
  }

  return (
    <div className="fs-panel overflow-hidden">
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-[var(--hairline)] px-4 py-3">
        <div>
          <h4 className="text-[13px] font-medium text-[var(--text-strong)]">
            Volatility categories and cleanup
          </h4>
          <p className="text-[12px] text-[var(--muted)]">
            SystemOne classifies queries by freshness sensitivity so evergreen answers persist longer while volatile topics refresh quickly.
          </p>
        </div>
        {canManage && (
          <div className="flex items-center gap-2">
            <Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => void onRunCleanup()}>
              Run cleanup sweep
            </Button>
            <Button
              type="button"
              size="sm"
              variant="outline"
              disabled={busy}
              onClick={() =>
                setPending({
                  title: "Purge project cache",
                  message:
                    "Remove all unpinned cached search and fetch entries for this project? Pinned entries remain protected.",
                  confirmLabel: "Purge cache",
                  options: { includePinned: false },
                })
              }
            >
              Purge project cache
            </Button>
          </div>
        )}
      </div>

      <table aria-label="Cache categories" className="fs-table">
        <thead>
          <tr>
            <th scope="col">Category</th>
            <th scope="col" className="text-right">Entries</th>
            <th scope="col" className="text-right">Pinned</th>
            <th scope="col" className="text-right">Size</th>
            <th scope="col" className="text-right">Hit rate</th>
            <th scope="col" className="text-right">Avg TTL</th>
            {canManage && <th scope="col" className="text-right">Action</th>}
          </tr>
        </thead>
        <tbody>
          {categories.map((row) =>
            categoryRow({ row, canManage, busy, onRequestClear: setPending })
          )}
        </tbody>
      </table>

      <ConfirmDialog
        open={pending !== null}
        title={pending?.title ?? ""}
        message={pending?.message ?? ""}
        confirmLabel={pending?.confirmLabel ?? "Confirm"}
        pending={busy}
        onConfirm={() => void confirmPurge()}
        onClose={() => setPending(null)}
      />
    </div>
  )
}
