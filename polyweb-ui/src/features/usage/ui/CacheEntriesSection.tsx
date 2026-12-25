import type { ReactNode } from "react"
import { Pin, PinOff, Search, Trash2 } from "lucide-react"
import { formatBytes, formatEntryKindLabel, type CacheEntryRecord, type CacheScope } from "@/domains/cache"
import { errorMessage } from "@/shared/api/http"
import { formatCacheOriginLabel, formatVolatilityLabel } from "@/shared/lib/cacheProvenance"
import { Button } from "@/shared/ui/button"
import { EmptyState } from "@/shared/ui/EmptyState"
import { LinkButton } from "@/shared/ui/LinkButton"
import { Section } from "@/shared/ui/Section"
import { Select } from "@/shared/ui/select"
import { Tag } from "@/shared/ui/Tag"
import {
  buildEntryDisplay, CATEGORY_OPTIONS, ENTRY_PAGE_SIZE, formatEntryFreshness, KIND_OPTIONS,
  PINNED_OPTIONS, type CategoryFilter, type EntryRowDisplay, type KindFilter, type useCacheEntries,
} from "../model/useCacheEntries"
import { UsageProviderCell } from "./UsageProviderCell"
import { renderUsageTable, type UsageColumn } from "./usageTableParts"

type EntriesCtrl = ReturnType<typeof useCacheEntries>
const BASE_COLS: readonly UsageColumn[] = [{ label: "Entry" }, { label: "Source" }, { label: "Category" }, { label: "Hits", numeric: true }, { label: "TTL", numeric: true }]
const ADMIN_COLS: readonly UsageColumn[] = [...BASE_COLS, { label: "Actions", actions: true }]

function entrySourceCell(entry: CacheEntryRecord): ReactNode {
  return (
    <td className="whitespace-nowrap">
      <UsageProviderCell provider={entry.provider} />
      <div className="flex items-center gap-1.5 text-[12px] text-[var(--muted)]">
        <span>{formatEntryKindLabel(entry.kind)}</span>
        {entry.origin !== undefined && (
          <Tag tone={entry.origin === "upstream" ? "seafoam" : "neutral"}>{formatCacheOriginLabel(entry.origin)}</Tag>
        )}
      </div>
    </td>
  )
}

function entryActionsCell(entry: CacheEntryRecord, target: string, ctrl: EntriesCtrl, onDeleteEntry: (entry: CacheEntryRecord) => void): ReactNode {
  const busy = ctrl.busyKey !== null
  return (
    <td className="fs-cell-actions">
      <div className="inline-flex items-center justify-end gap-1">
        <Button type="button" variant="ghost" size="sm" disabled={busy} aria-label={`${entry.pinned ? "Unpin" : "Pin"} ${target}`} onClick={() => ctrl.togglePin(entry)}>
          {entry.pinned ? <PinOff className="size-3.5" aria-hidden="true" /> : <Pin className="size-3.5" aria-hidden="true" />}{entry.pinned ? "Unpin" : "Pin"}
        </Button>
        <Button type="button" variant="ghost" size="sm" disabled={busy} aria-label={`Delete ${target}`} onClick={() => onDeleteEntry(entry)}><Trash2 className="size-3.5" aria-hidden="true" />Delete</Button>
      </div>
    </td>
  )
}

function renderEntryRow(entry: CacheEntryRecord, meta: EntryRowDisplay, opts: { canWrite: boolean; ctrl: EntriesCtrl; onDeleteEntry: (entry: CacheEntryRecord) => void }): ReactNode {
  const { ttl, age } = formatEntryFreshness(entry)
  return (
    <tr key={`${entry.kind}:${entry.entryId}`}>
      <td className="min-w-[200px] max-w-[340px]">
        <div className="line-clamp-2 font-mono text-[12px] leading-5 text-[var(--text-strong)] [overflow-wrap:anywhere]" title={entry.label}>{entry.label}</div>
        {(entry.pinned || meta.subtitle !== null) && (
          <div className="mt-1 flex flex-wrap items-center gap-2">
            {entry.pinned && <Tag tone="accent">Pinned</Tag>}
            {meta.subtitle !== null && <span className="tnum text-[11px] text-[var(--muted)]" title={`Entry key: ${entry.entryId.slice(0, 12)}`}>{meta.subtitle}</span>}
          </div>
        )}
      </td>
      {entrySourceCell(entry)}
      <td className="whitespace-nowrap"><div className="text-[var(--text-strong)]">{formatVolatilityLabel(entry.category)}</div><div className="tnum text-[12px] text-[var(--muted)]">{formatBytes(entry.payloadBytes)}</div></td>
      <td className="tnum text-right text-[var(--text-strong)]">{entry.hitCount.toLocaleString("en-US")}</td>
      <td className="tnum whitespace-nowrap text-right"><div className="text-[var(--text-strong)]">{ttl}</div><div className="text-[12px] text-[var(--muted)]">{age}</div></td>
      {opts.canWrite && entryActionsCell(entry, meta.target, opts.ctrl, opts.onDeleteEntry)}
    </tr>
  )
}

function renderFilterBar(ctrl: EntriesCtrl, showReset: boolean): ReactNode {
  const { filters, queryDraft, setQueryDraft, setFilter, resetFilters } = ctrl
  return (
    <div className="flex flex-wrap items-center gap-2">
      <form className="relative min-w-[200px] flex-1" onSubmit={(e) => { e.preventDefault(); setFilter({ queryFilter: queryDraft.trim() }) }}>
        <Search aria-hidden="true" className="pointer-events-none absolute top-1/2 left-2.5 size-3.5 -translate-y-1/2 text-[var(--muted)]" />
        <input type="search" maxLength={500} aria-label="Filter cached entries by query or URL" placeholder="Filter by query or URL" value={queryDraft} onChange={(e) => setQueryDraft(e.target.value)} className="fs-input pl-8" />
      </form>
      <Select id="cache-entries-kind" ariaLabel="Operation" align="end" className="fs-select-trigger w-[136px]" value={filters.kind} options={KIND_OPTIONS} onValueChange={(v) => setFilter({ kind: v as KindFilter })} />
      <Select id="cache-entries-category" ariaLabel="Category" align="end" className="fs-select-trigger w-[144px]" value={filters.category} options={CATEGORY_OPTIONS} onValueChange={(v) => setFilter({ category: v as CategoryFilter })} />
      <Select id="cache-entries-pinned" ariaLabel="Pinned" align="end" className="fs-select-trigger w-[128px]" value={filters.pinnedOnly ? "pinned" : "all"} options={PINNED_OPTIONS} onValueChange={(v) => setFilter({ pinnedOnly: v === "pinned" })} />
      {showReset && <Button type="button" size="form" variant="ghost" onClick={resetFilters}>Clear filters</Button>}
    </div>
  )
}

function renderEmptyEntries(ctrl: EntriesCtrl, total: number, opts: { canWrite: boolean; activeScope?: CacheScope; projectId: string }): ReactNode {
  if (total > 0 && ctrl.filters.offset > 0) return <EmptyState title="No entries on this page" description="Cached entries changed while you were browsing this page" action={<Button type="button" variant="outline" size="form" onClick={() => ctrl.setOffset(Math.max(0, ctrl.filters.offset - ENTRY_PAGE_SIZE))}>Previous page</Button>} />
  if (ctrl.hasFilters) return <EmptyState title="No entries match these filters" description="Adjust or clear your filters to view stored cache entries" action={<Button type="button" variant="outline" size="form" onClick={ctrl.resetFilters}>Clear filters</Button>} />
  if (opts.activeScope === "account") {
    const description = opts.canWrite
      ? "Change Cache scope to Project only or Shared read, private write in General → Caching to inspect or clear entries per project"
      : "Ask a project admin to change Cache scope in General → Caching to inspect entries per project"
    const action = opts.canWrite ? <LinkButton to={`/p/${opts.projectId}/settings?tab=caching`}>Open General → Caching</LinkButton> : undefined
    return <EmptyState title="Entries live in the account-shared cache" description={description} action={action} />
  }
  return <EmptyState title="No cached entries yet" description="Run searches or fetches in this project to populate the cache" />
}

function renderEntriesBody(ctrl: EntriesCtrl, opts: { canWrite: boolean; activeScope?: CacheScope; projectId: string; onDeleteEntry: (entry: CacheEntryRecord) => void }): ReactNode {
  const { entries, filters, setOffset } = ctrl
  if (entries.status === "loading") return <p role="status" className="text-[13px] text-[var(--muted)]">Loading cached entries…</p>
  if (entries.status === "error") return (
    <div className="space-y-3">
      <p role="alert" className="text-[13px] text-[var(--status-danger)]">Cached entries are unavailable: {errorMessage(entries.error, "Cached entries unavailable")}</p>
      <Button type="button" variant="outline" size="form" onClick={() => void entries.reload()}>Retry</Button>
    </div>
  )
  const { items, total } = entries.data
  if (items.length === 0) return renderEmptyEntries(ctrl, total, opts)
  const display = buildEntryDisplay(items), hasPrev = filters.offset > 0, hasNext = filters.offset + items.length < total
  return (
    <>
      {renderUsageTable({ label: "Cached entries", columns: opts.canWrite ? ADMIN_COLS : BASE_COLS, tableClassName: "[&_td]:px-3 [&_th]:px-3", rows: items.map((entry) => renderEntryRow(entry, display.get(`${entry.kind}:${entry.entryId}`) ?? { subtitle: null, target: entry.label }, { canWrite: opts.canWrite, ctrl, onDeleteEntry: opts.onDeleteEntry })) })}
      <div className="flex flex-wrap items-center justify-between gap-3 pt-1">
        <p className="tnum text-[12px] text-[var(--muted)]">Showing {(filters.offset + 1).toLocaleString("en-US")}–{Math.min(filters.offset + items.length, total).toLocaleString("en-US")} of {total.toLocaleString("en-US")} {total === 1 ? "entry" : "entries"}</p>
        {(hasPrev || hasNext) && <div className="flex items-center gap-2">
          <Button type="button" size="sm" variant="outline" disabled={!hasPrev} onClick={() => setOffset(Math.max(0, filters.offset - ENTRY_PAGE_SIZE))}>Previous</Button>
          <Button type="button" size="sm" variant="outline" disabled={!hasNext} onClick={() => setOffset(filters.offset + ENTRY_PAGE_SIZE)}>Next</Button>
        </div>}
      </div>
    </>
  )
}

function renderSectionActions(ctrl: EntriesCtrl, onClearCache: () => void): ReactNode {
  const busy = ctrl.busyKey !== null, empty = ctrl.entries.status === "ready" && !ctrl.hasFilters && ctrl.entries.data.total === 0
  return <>
    <Button type="button" size="form" variant="outline" disabled={busy || empty} pending={ctrl.busyKey === "sweep"} pendingLabel="Sweeping…" onClick={() => void ctrl.sweep()}>Sweep expired</Button>
    <Button type="button" size="form" variant="destructive" disabled={busy || empty} onClick={onClearCache}><Trash2 className="size-3.5" aria-hidden="true" />Clear cache</Button>
  </>
}

/** Filterable, paginated Cached Entries Explorer with admin pin, delete, sweep, and clear controls. */
export function CacheEntriesSection({ projectId, ctrl, canWrite, activeScope, onClearCache, onDeleteEntry }: { projectId: string; ctrl: EntriesCtrl; canWrite: boolean; activeScope?: CacheScope; onClearCache: () => void; onDeleteEntry: (entry: CacheEntryRecord) => void }) {
  const ready = ctrl.entries.status === "ready" ? ctrl.entries.data : null
  const showReset = ctrl.hasFilters && !(ready !== null && ready.items.length === 0 && ready.total === 0)
  return (
    <Section title="Cached entries" description="Inspect stored search queries and fetched URLs in this project" actions={canWrite ? renderSectionActions(ctrl, onClearCache) : undefined}>
      <div className="space-y-3">
        {renderFilterBar(ctrl, showReset)}
        {ctrl.actionError !== null && <p role="alert" className="text-[13px] text-[var(--status-danger)]">{ctrl.actionError}</p>}
        {ctrl.actionError === null && ctrl.statusNote !== null && <p role="status" className="text-[12px] text-[var(--muted)]">{ctrl.statusNote}</p>}
        {renderEntriesBody(ctrl, { canWrite, activeScope, projectId, onDeleteEntry })}
      </div>
    </Section>
  )
}
