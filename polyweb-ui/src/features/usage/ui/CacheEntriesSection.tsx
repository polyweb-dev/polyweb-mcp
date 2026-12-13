import type { ReactNode } from "react"
import { Pin, PinOff, Search, Trash2 } from "lucide-react"
import { formatBytes, formatEntryKindLabel, type CacheEntryRecord } from "@/domains/cache"
import { errorMessage } from "@/shared/api/http"
import { formatVolatilityLabel } from "@/shared/lib/cacheProvenance"
import { Button } from "@/shared/ui/button"
import { EmptyState } from "@/shared/ui/EmptyState"
import { Section } from "@/shared/ui/Section"
import { Select } from "@/shared/ui/select"
import { Tag } from "@/shared/ui/Tag"
import {
  CATEGORY_OPTIONS, duplicateLabels, entryActionTarget, ENTRY_PAGE_SIZE, formatEntryFreshness,
  KIND_OPTIONS, PINNED_OPTIONS, useCacheEntries, type CategoryFilter, type KindFilter,
} from "../model/useCacheEntries"
import { UsageProviderCell } from "./UsageProviderCell"
import { renderUsageTable, type UsageColumn } from "./usageTableParts"

type EntriesCtrl = ReturnType<typeof useCacheEntries>
const BASE_COLS: readonly UsageColumn[] = [{ label: "Entry" }, { label: "Source" }, { label: "Category" }, { label: "Hits", numeric: true }, { label: "TTL", numeric: true }]
const ADMIN_COLS: readonly UsageColumn[] = [...BASE_COLS, { label: "Actions", actions: true }]

function renderEntryRow(entry: CacheEntryRecord, duplicated: boolean, canWrite: boolean, ctrl: EntriesCtrl): ReactNode {
  const { ttl, age } = formatEntryFreshness(entry)
  const target = entryActionTarget(entry, duplicated)
  const busy = ctrl.busyKey !== null
  return (
    <tr key={`${entry.kind}:${entry.entryId}`}>
      <td className="min-w-[200px] max-w-[340px]">
        <div className="line-clamp-2 font-mono text-[12px] leading-5 text-[var(--text-strong)] [overflow-wrap:anywhere]" title={entry.label}>{entry.label}</div>
        {(entry.pinned || duplicated) && (
          <div className="mt-1 flex flex-wrap items-center gap-2">
            {entry.pinned && <Tag tone="accent">Pinned</Tag>}
            {duplicated && <span className="font-mono text-[11px] text-[var(--muted)]" title={entry.entryId}>Key {entry.entryId.slice(0, 8)}</span>}
          </div>
        )}
      </td>
      <td className="whitespace-nowrap"><UsageProviderCell provider={entry.provider} /><div className="text-[12px] text-[var(--muted)]">{formatEntryKindLabel(entry.kind)}</div></td>
      <td className="whitespace-nowrap"><div className="text-[var(--text-strong)]">{formatVolatilityLabel(entry.category)}</div><div className="tnum text-[12px] text-[var(--muted)]">{formatBytes(entry.payloadBytes)}</div></td>
      <td className="tnum text-right text-[var(--text-strong)]">{entry.hitCount.toLocaleString("en-US")}</td>
      <td className="tnum whitespace-nowrap text-right"><div className="text-[var(--text-strong)]">{ttl}</div><div className="text-[12px] text-[var(--muted)]">{age}</div></td>
      {canWrite && (
        <td className="fs-cell-actions">
          <div className="inline-flex items-center justify-end gap-1">
            <Button type="button" variant="ghost" size="sm" disabled={busy} aria-label={`${entry.pinned ? "Unpin" : "Pin"} ${target}`} onClick={() => ctrl.togglePin(entry)}>
              {entry.pinned ? <PinOff className="size-3.5" aria-hidden="true" /> : <Pin className="size-3.5" aria-hidden="true" />}{entry.pinned ? "Unpin" : "Pin"}
            </Button>
            <Button type="button" variant="ghost" size="sm" disabled={busy} aria-label={`Delete ${target}`} onClick={() => ctrl.deleteEntry(entry)}><Trash2 className="size-3.5" aria-hidden="true" />Delete</Button>
          </div>
        </td>
      )}
    </tr>
  )
}

function renderFilterBar(ctrl: EntriesCtrl, showReset: boolean): ReactNode {
  const { filters, queryDraft, setQueryDraft, setFilter, resetFilters } = ctrl
  return (
    <div className="flex flex-wrap items-center gap-2">
      <form className="relative min-w-[200px] flex-1" onSubmit={(e) => { e.preventDefault(); setFilter({ queryFilter: queryDraft.trim() }) }}>
        <Search aria-hidden="true" className="pointer-events-none absolute top-1/2 left-2.5 size-3.5 -translate-y-1/2 text-[var(--muted)]" />
        <input type="search" aria-label="Filter cached entries by query or URL" placeholder="Filter by query or URL" value={queryDraft} onChange={(e) => setQueryDraft(e.target.value)} className="fs-input pl-8" />
      </form>
      <Select id="cache-entries-kind" ariaLabel="Operation" align="end" className="fs-select-trigger w-[136px]" value={filters.kind} options={KIND_OPTIONS} onValueChange={(v) => setFilter({ kind: v as KindFilter })} />
      <Select id="cache-entries-category" ariaLabel="Category" align="end" className="fs-select-trigger w-[144px]" value={filters.category} options={CATEGORY_OPTIONS} onValueChange={(v) => setFilter({ category: v as CategoryFilter })} />
      <Select id="cache-entries-pinned" ariaLabel="Pinned" align="end" className="fs-select-trigger w-[128px]" value={filters.pinnedOnly ? "pinned" : "all"} options={PINNED_OPTIONS} onValueChange={(v) => setFilter({ pinnedOnly: v === "pinned" })} />
      {showReset && <Button type="button" size="form" variant="ghost" onClick={resetFilters}>Clear filters</Button>}
    </div>
  )
}

function renderEntriesBody(ctrl: EntriesCtrl, canWrite: boolean): ReactNode {
  const { entries, filters, hasFilters, resetFilters, setOffset } = ctrl
  if (entries.status === "loading") return <p role="status" className="text-[13px] text-[var(--muted)]">Loading cached entries…</p>
  if (entries.status === "error") {
    return (
      <div className="space-y-3">
        <p role="alert" className="text-[13px] text-[var(--status-danger)]">Cached entries are unavailable: {errorMessage(entries.error, "Cached entries unavailable")}</p>
        <Button type="button" variant="outline" size="form" onClick={() => void entries.reload()}>Retry</Button>
      </div>
    )
  }
  const { items, total } = entries.data
  if (items.length === 0) {
    return hasFilters
      ? <EmptyState title="No entries match these filters" description="Adjust or clear your filters to view stored cache entries" action={<Button type="button" variant="outline" size="form" onClick={resetFilters}>Clear filters</Button>} />
      : <EmptyState title="No cached entries yet" description="Run searches or fetches in this project to populate the cache" />
  }
  const dupes = duplicateLabels(items)
  const hasPrev = filters.offset > 0
  const hasNext = filters.offset + items.length < total
  return (
    <>
      {renderUsageTable({ label: "Cached entries", columns: canWrite ? ADMIN_COLS : BASE_COLS, tableClassName: "[&_td]:px-3 [&_th]:px-3", rows: items.map((entry) => renderEntryRow(entry, dupes.has(entry.label), canWrite, ctrl)) })}
      <div className="flex flex-wrap items-center justify-between gap-3 pt-1">
        <p className="tnum text-[12px] text-[var(--muted)]">Showing {(filters.offset + 1).toLocaleString("en-US")}–{Math.min(filters.offset + items.length, total).toLocaleString("en-US")} of {total.toLocaleString("en-US")} {total === 1 ? "entry" : "entries"}</p>
        {(hasPrev || hasNext) && (
          <div className="flex items-center gap-2">
            <Button type="button" size="sm" variant="outline" disabled={!hasPrev} onClick={() => setOffset(Math.max(0, filters.offset - ENTRY_PAGE_SIZE))}>Previous</Button>
            <Button type="button" size="sm" variant="outline" disabled={!hasNext} onClick={() => setOffset(filters.offset + ENTRY_PAGE_SIZE)}>Next</Button>
          </div>
        )}
      </div>
    </>
  )
}

/** Filterable, paginated Cached Entries Explorer with admin pin, delete, sweep, and clear controls. */
export function CacheEntriesSection({
  accountId, projectId, canWrite, refreshEpoch, externalNotice, onClearCache, onMutated,
}: {
  accountId: string; projectId: string; canWrite: boolean
  refreshEpoch: number; externalNotice: string | null; onClearCache: () => void; onMutated: () => void
}) {
  const ctrl = useCacheEntries(accountId, projectId, refreshEpoch, onMutated)
  const isFilteredEmpty = ctrl.hasFilters && ctrl.entries.status === "ready" && ctrl.entries.data.items.length === 0
  const notice = ctrl.statusNote ?? externalNotice
  return (
    <Section
      title="Cached entries" description="Inspect stored search queries and fetched URLs in this project"
      actions={canWrite ? <>
        <Button type="button" size="form" variant="outline" pending={ctrl.busyKey === "sweep"} pendingLabel="Sweeping…" onClick={() => void ctrl.sweep()}>Sweep expired</Button>
        <Button type="button" size="form" variant="destructive" onClick={onClearCache}><Trash2 className="size-3.5" aria-hidden="true" />Clear cache</Button>
      </> : undefined}
    >
      <div className="space-y-3">
        {renderFilterBar(ctrl, ctrl.hasFilters && !isFilteredEmpty)}
        {ctrl.actionError !== null && <p role="alert" className="text-[13px] text-[var(--status-danger)]">{ctrl.actionError}</p>}
        {ctrl.actionError === null && notice !== null && <p role="status" className="text-[12px] text-[var(--muted)]">{notice}</p>}
        {renderEntriesBody(ctrl, canWrite)}
      </div>
    </Section>
  )
}
