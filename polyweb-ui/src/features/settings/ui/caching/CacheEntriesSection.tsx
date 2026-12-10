import { Pin, Trash2 } from "lucide-react"
import {
  categoryLabel,
  categoryTone,
  formatBytes,
  formatCacheAge,
  formatScopeLabel,
} from "@/domains/cache"
import type { CacheEntriesResponse, CacheEntrySummary } from "@/domains/cache"
import { providerIdentity } from "@/domains/providers"
import type { ScopedResourceState } from "@/shared/lib/useScopedResource"
import { Button } from "@/shared/ui/button"
import { Section } from "@/shared/ui/Section"
import { SegmentedControl } from "@/shared/ui/SegmentedControl"
import { Switch } from "@/shared/ui/Switch"
import { Tag } from "@/shared/ui/Tag"
import type { CacheEntryKindFilter } from "../../model/useCacheSettingsData"

const KIND_TO_LABEL: Record<CacheEntryKindFilter, string> = {
  all: "All",
  search: "Search",
  fetch: "Fetch",
}

const LABEL_TO_KIND: Record<string, CacheEntryKindFilter> = {
  All: "all",
  Search: "search",
  Fetch: "fetch",
}

export interface CacheEntriesSectionProps {
  entries: ScopedResourceState<CacheEntriesResponse>
  kindFilter: CacheEntryKindFilter
  pinnedOnly: boolean
  canManage: boolean
  busy: boolean
  onKindChange: (kind: CacheEntryKindFilter) => void
  onPinnedOnlyChange: (pinned: boolean) => void
  onTogglePin: (entryId: string, pinned: boolean) => Promise<void>
  onDelete: (entryId: string) => Promise<void>
}

function entryRow(options: {
  entry: CacheEntrySummary
  canManage: boolean
  busy: boolean
  onTogglePin: (entryId: string, pinned: boolean) => Promise<void>
  onDelete: (entryId: string) => Promise<void>
}) {
  const { entry, canManage, busy, onTogglePin, onDelete } = options
  const providerName = providerIdentity(entry.provider).name || entry.provider
  const scopeLabel = formatScopeLabel(entry.scope)
  return (
    <tr key={entry.entryId}>
      <td className="max-w-[340px]">
        <div className="flex items-center gap-1.5">
          <span
            className="truncate font-mono text-[12px] text-[var(--text-strong)]"
            title={entry.label}
          >
            {entry.label}
          </span>
          {entry.pinned && <Tag tone="warning">Pinned</Tag>}
        </div>
        <span className="text-[11px] text-[var(--muted)]" title={entry.scope}>
          {providerName} · {scopeLabel}
        </span>
      </td>
      <td className="capitalize text-[var(--muted)]">{entry.kind}</td>
      <td>
        <Tag tone={categoryTone(entry.category)}>{categoryLabel(entry.category)}</Tag>
      </td>
      <td className="tnum text-right text-[var(--text-strong)]">
        {entry.hitCount.toLocaleString("en-US")}
      </td>
      <td className="tnum text-right text-[var(--muted)]" title={entry.createdAt}>
        {formatCacheAge(entry.ageSeconds, entry.createdAt)}
      </td>
      <td className="tnum text-right text-[var(--muted)]">{formatBytes(entry.payloadBytes)}</td>
      {canManage && (
        <td className="text-right">
          <div className="inline-flex items-center justify-end gap-1">
            <Button
              type="button"
              size="icon-sm"
              variant="ghost"
              disabled={busy}
              title={entry.pinned ? "Unpin entry" : "Pin entry to prevent eviction"}
              aria-label={entry.pinned ? `Unpin ${entry.label}` : `Pin ${entry.label}`}
              aria-pressed={entry.pinned}
              onClick={() => void onTogglePin(entry.entryId, !entry.pinned)}
            >
              <Pin
                className={`size-3.5 ${entry.pinned ? "text-[var(--accent-gold)]" : "text-[var(--muted)]"}`}
                aria-hidden="true"
              />
            </Button>
            <Button
              type="button"
              size="icon-sm"
              variant="ghost"
              disabled={busy}
              title="Delete cached entry"
              aria-label={`Delete ${entry.label}`}
              onClick={() => void onDelete(entry.entryId)}
            >
              <Trash2 className="size-3.5 text-[var(--muted)]" aria-hidden="true" />
            </Button>
          </div>
        </td>
      )}
    </tr>
  )
}

/**
 * Inspectable table of cached search queries and fetched URLs with pinning
 * (protects entries from LRU eviction and category clears) and single-entry delete.
 */
export function CacheEntriesSection({
  entries,
  kindFilter,
  pinnedOnly,
  canManage,
  busy,
  onKindChange,
  onPinnedOnlyChange,
  onTogglePin,
  onDelete,
}: CacheEntriesSectionProps) {
  return (
    <Section
      title="Cached entries"
      description="Inspect active cached searches and fetched pages, or pin critical entries so they survive cleanup"
      actions={
        <div className="flex flex-wrap items-center gap-3">
          <Switch checked={pinnedOnly} onChange={onPinnedOnlyChange} label="Pinned only" />
          <SegmentedControl
            options={["All", "Search", "Fetch"]}
            value={KIND_TO_LABEL[kindFilter]}
            onChange={(label) => onKindChange(LABEL_TO_KIND[label] ?? "all")}
            ariaLabel="Filter cached entries by kind"
          />
        </div>
      }
      panel
    >
      {entries.status === "loading" && (
        <p role="status" className="p-4 text-[13px] text-[var(--muted)]">
          Loading cached entries…
        </p>
      )}
      {entries.status === "error" && (
        <p role="alert" className="p-4 text-[13px] text-[var(--status-danger)]">
          Could not load cached entries.
        </p>
      )}
      {entries.status === "ready" && entries.data.items.length === 0 && (
        <p className="p-6 text-center text-[13px] text-[var(--muted)]">
          No cached entries match this filter yet.
        </p>
      )}
      {entries.status === "ready" && entries.data.items.length > 0 && (
        <table aria-label="Cached entries" className="fs-table">
          <thead>
            <tr>
              <th scope="col">Query / URL</th>
              <th scope="col">Type</th>
              <th scope="col">Category</th>
              <th scope="col" className="text-right">Hits</th>
              <th scope="col" className="text-right">Age</th>
              <th scope="col" className="text-right">Size</th>
              {canManage && <th scope="col" className="text-right">Actions</th>}
            </tr>
          </thead>
          <tbody>
            {entries.data.items.map((entry) =>
              entryRow({ entry, canManage, busy, onTogglePin, onDelete })
            )}
          </tbody>
        </table>
      )}
    </Section>
  )
}
