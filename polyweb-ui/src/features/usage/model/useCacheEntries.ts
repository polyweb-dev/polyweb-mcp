/** Controller hooks and pure formatters for the Cached Entries Explorer and purge dialog. */
import { useCallback, useEffect, useState } from "react"
import {
  cleanupProjectCache, deleteProjectCacheEntry, formatEntryKindLabel, listProjectCacheEntries,
  patchProjectCacheEntry, purgeProjectCache, type CacheCategoryStats, type CacheCleanupResult,
  type CacheEntryKind, type CacheEntryRecord, type CacheVolatilityTier,
} from "@/domains/cache"
import { errorMessage } from "@/shared/api/http"
import { formatCacheDuration, formatVolatilityLabel } from "@/shared/lib/cacheProvenance"
import { useScopedResource } from "@/shared/lib/useScopedResource"
import type { SelectOption } from "@/shared/ui/select"
import { usageProviderLabel } from "./usageView"

export type KindFilter = "all" | CacheEntryKind
export type CategoryFilter = "all" | CacheVolatilityTier
export const ENTRY_PAGE_SIZE = 25
export const KIND_OPTIONS: SelectOption[] = [{ value: "all", label: "All operations" }, { value: "search", label: "Search" }, { value: "fetch", label: "Fetch" }]
export const PINNED_OPTIONS: SelectOption[] = [{ value: "all", label: "All entries" }, { value: "pinned", label: "Pinned only" }]
export const CATEGORY_OPTIONS: SelectOption[] = [
  { value: "all", label: "All categories" }, { value: "evergreen", label: "Evergreen" },
  { value: "semi_static", label: "Semi-static" }, { value: "dynamic", label: "Dynamic" }, { value: "realtime", label: "Realtime" },
]

interface EntryFilters { kind: KindFilter; category: CategoryFilter; pinnedOnly: boolean; queryFilter: string; offset: number }
interface PurgeTarget { category?: CacheVolatilityTier; title: string; message: string; confirmLabel: string; pinnedHint: string | null }
const INIT: EntryFilters = { kind: "all", category: "all", pinnedOnly: false, queryFilter: "", offset: 0 }
const plural = (n: number): string => (n === 1 ? "entry" : "entries")

export function duplicateLabels(items: readonly CacheEntryRecord[]): Set<string> {
  const seen = new Set<string>(), dupes = new Set<string>()
  for (const item of items) (seen.has(item.label) ? dupes : seen).add(item.label)
  return dupes
}

export function formatEntryFreshness(entry: CacheEntryRecord): { ttl: string; age: string } {
  const age = `Age ${formatCacheDuration(entry.ageSeconds)}`
  const createdMs = Date.parse(entry.createdAt), expiresMs = Date.parse(entry.expiresAt)
  if (!Number.isFinite(createdMs) || !Number.isFinite(expiresMs)) return { ttl: "—", age }
  const remaining = Math.max(0, Math.round((expiresMs - createdMs) / 1000) - entry.ageSeconds)
  return { ttl: remaining > 0 ? `${formatCacheDuration(remaining)} left` : "Expired", age }
}

export function entryActionTarget(entry: CacheEntryRecord, duplicated: boolean): string {
  const label = entry.label.length > 48 ? `${entry.label.slice(0, 47)}…` : entry.label
  const base = `${usageProviderLabel(entry.provider)}, ${formatEntryKindLabel(entry.kind)}`
  return `${label} (${duplicated ? `${base}, key ${entry.entryId.slice(0, 8)}` : base})`
}

function cleanupNotice(res: CacheCleanupResult, mode: "purge" | "cleanup"): string {
  const n = mode === "purge" ? res.purgedRemoved : res.expiredRemoved + res.evictedRemoved
  if (mode === "purge") return n > 0 ? `Cleared ${n.toLocaleString("en-US")} cached ${plural(n)}` : "No cached entries removed"
  return n > 0 ? `Removed ${n.toLocaleString("en-US")} expired ${plural(n)}` : "No expired entries to remove"
}

function entrySpec(row?: CacheCategoryStats): PurgeTarget {
  if (!row) return { title: "Clear project cache?", confirmLabel: "Clear cache", message: "Remove stored search and fetch cache entries for this project", pinnedHint: "Also remove entries pinned to stay protected from eviction" }
  const label = formatVolatilityLabel(row.category)
  return {
    category: row.category, title: `Clear ${label} entries?`, confirmLabel: "Clear entries",
    pinnedHint: row.pinnedEntries > 0 ? `${row.pinnedEntries.toLocaleString("en-US")} pinned ${plural(row.pinnedEntries)} in this category` : null,
    message: `Remove ${row.entries.toLocaleString("en-US")} stored ${label.toLowerCase()} ${plural(row.entries)} from this project's cache`,
  }
}

export function useCachePurgeDialog(projectId: string, onPurged: (notice: string) => void) {
  const [target, setTarget] = useState<PurgeTarget | null>(null)
  const [includePinned, setIncludePinned] = useState(false)
  const [pending, setPending] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const open = (row?: CacheCategoryStats) => { setError(null); setIncludePinned(false); setTarget(entrySpec(row)) }
  const confirm = async () => {
    if (target === null) return
    setPending(true); setError(null)
    try {
      const res = await purgeProjectCache(projectId, { category: target.category, includePinned })
      setTarget(null); setIncludePinned(false); onPurged(cleanupNotice(res, "purge"))
    } catch (err) { setError(errorMessage(err, "Could not clear cached entries")) }
    finally { setPending(false) }
  }
  return { target, includePinned, setIncludePinned, pending, error, confirm, openProject: () => open(), openCategory: open, close: () => { if (!pending) { setTarget(null); setError(null) } } }
}

function useEntryWrites(projectId: string, onDone: (stepBack: boolean) => void) {
  const [busyKey, setBusyKey] = useState<string | null>(null)
  const [statusNote, setStatusNote] = useState<string | null>(null)
  const [actionError, setActionError] = useState<string | null>(null)
  const runWrite = async (key: string, fn: () => Promise<string>, stepBack = false) => {
    setBusyKey(key); setActionError(null)
    try { setStatusNote(await fn()); onDone(stepBack) }
    catch (err) { setActionError(errorMessage(err, "Cache action failed")) }
    finally { setBusyKey(null) }
  }
  return {
    busyKey, statusNote, actionError,
    sweep: () => runWrite("sweep", async () => cleanupNotice(await cleanupProjectCache(projectId), "cleanup")),
    togglePin: (e: CacheEntryRecord) => void runWrite(e.entryId, async () =>
      (await patchProjectCacheEntry(projectId, e.entryId, !e.pinned, e.kind)).pinned ? "Entry pinned" : "Entry unpinned"),
    deleteEntry: (e: CacheEntryRecord, stepBack: boolean) => void runWrite(e.entryId, async () => {
      await deleteProjectCacheEntry(projectId, e.entryId, e.kind); return "Entry deleted"
    }, stepBack),
  }
}

export function useCacheEntries(accountId: string, projectId: string, refreshEpoch: number, onMutated: () => void) {
  const [f, setF] = useState<EntryFilters>(INIT)
  const [queryDraft, setQueryDraft] = useState("")
  useEffect(() => {
    const trimmed = queryDraft.trim()
    if (trimmed === f.queryFilter) return
    const timer = window.setTimeout(() => setF((prev) => ({ ...prev, queryFilter: trimmed, offset: 0 })), 200)
    return () => window.clearTimeout(timer)
  }, [queryDraft, f.queryFilter])
  const load = useCallback((signal: AbortSignal) => listProjectCacheEntries(projectId, {
    limit: ENTRY_PAGE_SIZE, offset: f.offset, kind: f.kind === "all" ? undefined : f.kind,
    category: f.category === "all" ? undefined : f.category, pinnedOnly: f.pinnedOnly, queryFilter: f.queryFilter,
  }, signal), [projectId, f])
  const entries = useScopedResource({ scopeKey: `cache-entries:${accountId}:${projectId}:${refreshEpoch}:${f.offset}:${f.kind}:${f.category}:${f.pinnedOnly}:${f.queryFilter}`, load })
  const writes = useEntryWrites(projectId, (stepBack) => {
    if (stepBack) setF((prev) => ({ ...prev, offset: Math.max(0, prev.offset - ENTRY_PAGE_SIZE) }))
    else void entries.reload()
    onMutated()
  })
  const canStepBack = entries.status === "ready" && entries.data.items.length === 1 && f.offset > 0
  return {
    entries, filters: f, queryDraft, setQueryDraft, ...writes,
    hasFilters: f.queryFilter !== "" || f.kind !== "all" || f.category !== "all" || f.pinnedOnly,
    deleteEntry: (entry: CacheEntryRecord) => writes.deleteEntry(entry, canStepBack),
    setFilter: (patch: Partial<EntryFilters>) => setF((prev) => ({ ...prev, ...patch, offset: 0 })),
    setOffset: (offset: number) => setF((prev) => ({ ...prev, offset })),
    resetFilters: () => { setQueryDraft(""); setF(INIT) },
  }
}
