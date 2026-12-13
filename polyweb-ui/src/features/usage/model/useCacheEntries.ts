/** Controller hooks and pure formatters for the Cached Entries Explorer and purge dialog. */
import { useCallback, useEffect, useRef, useState } from "react"
import {
  cleanupProjectCache, deleteProjectCacheEntry, formatBytes, formatEntryKindLabel, listProjectCacheEntries,
  patchProjectCacheEntry, purgeProjectCache, type CacheCategoryStats, type CacheCleanupResult,
  type CacheEntryKind, type CacheEntryRecord, type CacheVolatilityTier,
} from "@/domains/cache"
import { errorMessage } from "@/shared/api/http"
import { formatCacheDuration, formatVolatilityLabel } from "@/shared/lib/cacheProvenance"
import { formatDateTime } from "@/shared/lib/formatTime"
import { useScopedResource } from "@/shared/lib/useScopedResource"
import type { SelectOption } from "@/shared/ui/select"
import { usageProviderLabel } from "./usageView"

export type KindFilter = "all" | CacheEntryKind
export type CategoryFilter = "all" | CacheVolatilityTier
export interface EntryRowDisplay { subtitle: string | null; target: string }
type CacheSyncMode = "reload" | "resetOffset" | "stepBack"
interface EntryFilters { kind: KindFilter; category: CategoryFilter; pinnedOnly: boolean; queryFilter: string; offset: number }
type PurgeTarget =
  | { kind: "purge"; category?: CacheVolatilityTier; title: string; message: string; confirmLabel: string; pinnedHint: string | null }
  | { kind: "entry"; entry: CacheEntryRecord; stepBack: boolean; title: string; message: string; confirmLabel: string; pinnedHint: null }

export const ENTRY_PAGE_SIZE = 25
export const KIND_OPTIONS: SelectOption[] = [{ value: "all", label: "All operations" }, { value: "search", label: "Search" }, { value: "fetch", label: "Fetch" }]
export const PINNED_OPTIONS: SelectOption[] = [{ value: "all", label: "All entries" }, { value: "pinned", label: "Pinned only" }]
export const CATEGORY_OPTIONS: SelectOption[] = [
  { value: "all", label: "All categories" },
  ...(["evergreen", "semi_static", "dynamic", "realtime"] as const).map((value) => ({ value, label: formatVolatilityLabel(value) })),
]
const INIT: EntryFilters = { kind: "all", category: "all", pinnedOnly: false, queryFilter: "", offset: 0 }
const plural = (n: number): string => (n === 1 ? "entry" : "entries")
const shortLabel = (label: string): string => (label.length > 48 ? `${label.slice(0, 47)}…` : label)

export function formatEntryFreshness(entry: CacheEntryRecord): { ttl: string; age: string } {
  const age = `Age ${formatCacheDuration(entry.ageSeconds)}`
  const createdMs = Date.parse(entry.createdAt), expiresMs = Date.parse(entry.expiresAt)
  if (!Number.isFinite(createdMs) || !Number.isFinite(expiresMs)) return { ttl: "—", age }
  const remaining = Math.max(0, Math.round((expiresMs - createdMs) / 1000) - entry.ageSeconds)
  return { ttl: remaining > 0 ? `${formatCacheDuration(remaining)} left` : "Expired", age }
}
function attrLabel(e: CacheEntryRecord): string | null {
  if (e.kind === "search" && e.cachedLimit) return `Limit ${e.cachedLimit.toLocaleString("en-US")}`
  if (e.kind === "fetch" && e.maxChars) return `Max ${e.maxChars.toLocaleString("en-US")} chars`
  return null
}
function narrowBy(e: CacheEntryRecord, scope: readonly CacheEntryRecord[], keyOf: (item: CacheEntryRecord) => string | null): { match: string | null; next: readonly CacheEntryRecord[] } {
  const val = keyOf(e)
  if (!val) return { match: null, next: scope }
  const same = scope.filter((p) => keyOf(p) === val)
  return same.length === 1 && scope.length > 1 ? { match: val, next: scope } : { match: null, next: same.length > 1 ? same : scope }
}
const DISAMBIGUATOR_KEYS: ReadonlyArray<(item: CacheEntryRecord) => string | null> = [
  attrLabel,
  (p) => (p.createdAt ? `Stored ${formatDateTime(p.createdAt)}` : null),
  (p) => formatBytes(p.payloadBytes),
  (p) => `${p.hitCount.toLocaleString("en-US")} ${p.hitCount === 1 ? "hit" : "hits"}`,
]
function disambiguator(e: CacheEntryRecord, peers: readonly CacheEntryRecord[]): string {
  let scope = peers
  for (const keyOf of DISAMBIGUATOR_KEYS) {
    const step = narrowBy(e, scope, keyOf)
    if (step.match !== null) return step.match
    scope = step.next
  }
  const idx = scope.findIndex((p) => p.kind === e.kind && p.entryId === e.entryId)
  return `Variant ${idx >= 0 ? idx + 1 : 1}`
}
export function buildEntryDisplay(items: readonly CacheEntryRecord[]): Map<string, EntryRowDisplay> {
  const byLabel = new Map<string, CacheEntryRecord[]>(), counts = new Map<string, number>()
  const inc = (key: string) => counts.set(key, (counts.get(key) ?? 0) + 1)
  for (const item of items) byLabel.set(item.label, [...(byLabel.get(item.label) ?? []), item])
  const draft = items.map((e) => {
    const peers = byLabel.get(e.label) ?? [], subtitle = peers.length > 1 ? disambiguator(e, peers) : null
    const base = `${shortLabel(e.label)} (${usageProviderLabel(e.provider)}, ${formatEntryKindLabel(e.kind)})`
    inc(base); return { e, subtitle, base }
  })
  const named = draft.map((r) => {
    const full = (counts.get(r.base) ?? 0) > 1 && r.subtitle ? `${r.base.slice(0, -1)}, ${r.subtitle})` : r.base
    inc(`f:${full}`); return { ...r, full }
  })
  return new Map(named.map(({ e, subtitle, full }) => [`${e.kind}:${e.entryId}`, { subtitle, target: (counts.get(`f:${full}`) ?? 0) > 1 ? `${full.slice(0, -1)}, key ${e.entryId.slice(0, 8)})` : full }]))
}
function cleanupNotice(res: CacheCleanupResult, mode: "purge" | "cleanup"): string {
  const n = mode === "purge" ? res.purgedRemoved : res.expiredRemoved + res.evictedRemoved
  if (mode === "purge") return n > 0 ? `Cleared ${n.toLocaleString("en-US")} cached ${plural(n)}` : "No cached entries removed"
  const kind = res.evictedRemoved > 0 ? "expired or evicted" : "expired"
  return n > 0 ? `Removed ${n.toLocaleString("en-US")} ${kind} ${plural(n)}` : "No expired entries to remove"
}
function purgeSpec(row?: CacheCategoryStats): PurgeTarget {
  if (!row) return { kind: "purge", title: "Clear project cache?", confirmLabel: "Clear cache", message: "Remove stored search and fetch cache entries for this project", pinnedHint: "Also remove entries pinned to stay protected from eviction" }
  const label = formatVolatilityLabel(row.category)
  return {
    kind: "purge", category: row.category, title: `Clear ${label} entries?`, confirmLabel: "Clear entries",
    pinnedHint: row.pinnedEntries > 0 ? `${row.pinnedEntries.toLocaleString("en-US")} pinned ${plural(row.pinnedEntries)} in this category` : null,
    message: `Remove ${row.entries.toLocaleString("en-US")} stored ${label.toLowerCase()} ${plural(row.entries)} from this project's cache`,
  }
}

async function runPurgeTarget(projectId: string, target: PurgeTarget, includePinned: boolean): Promise<readonly [string, CacheSyncMode]> {
  if (target.kind === "entry") { await deleteProjectCacheEntry(projectId, target.entry.entryId, target.entry.kind); return ["Entry deleted", target.stepBack ? "stepBack" : "reload"] }
  return [cleanupNotice(await purgeProjectCache(projectId, { category: target.category, includePinned }), "purge"), "resetOffset"]
}

export function useCachePurgeDialog(projectId: string, onDone: (notice: string, mode: CacheSyncMode) => void) {
  const [target, setTarget] = useState<PurgeTarget | null>(null)
  const [includePinned, setIncludePinned] = useState(false)
  const [pending, setPending] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const inFlightRef = useRef(false)
  const open = (next: PurgeTarget) => { if (!inFlightRef.current) { setError(null); setIncludePinned(false); setTarget(next) } }
  const confirm = async () => {
    if (target === null || inFlightRef.current) return
    inFlightRef.current = true; setPending(true); setError(null)
    try {
      const [notice, mode] = await runPurgeTarget(projectId, target, includePinned)
      setTarget(null); setIncludePinned(false); onDone(notice, mode)
    } catch (err) { setError(errorMessage(err, target.kind === "entry" ? "Could not delete cached entry" : "Could not clear cached entries")) }
    finally { inFlightRef.current = false; setPending(false) }
  }
  return {
    target, includePinned, setIncludePinned, pending, error, confirm,
    openProject: () => open(purgeSpec()), openCategory: (row: CacheCategoryStats) => open(purgeSpec(row)),
    openEntry: (entry: CacheEntryRecord, stepBack: boolean) => open({
      kind: "entry", entry, stepBack, title: "Delete cached entry?", confirmLabel: "Delete entry", pinnedHint: null,
      message: `Remove "${shortLabel(entry.label)}" (${usageProviderLabel(entry.provider)}, ${formatEntryKindLabel(entry.kind)}) from this project's cache`,
    }),
    close: () => { if (!inFlightRef.current) { setTarget(null); setError(null) } },
  }
}

export function useCacheEntries(accountId: string, projectId: string, enabled: boolean, onMutated: () => void) {
  const [f, setF] = useState<EntryFilters>(INIT)
  const [queryDraft, setQueryDraft] = useState("")
  const [busyKey, setBusyKey] = useState<string | null>(null)
  const [statusNote, setStatusNote] = useState<string | null>(null)
  const [actionError, setActionError] = useState<string | null>(null)
  const inFlightRef = useRef(false), offsetRef = useRef(0)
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
  const entries = useScopedResource({ scopeKey: `cache-entries:${accountId}:${projectId}:${f.offset}:${f.kind}:${f.category}:${f.pinnedOnly}:${f.queryFilter}`, load, enabled })
  const reloadRef = useRef(entries.reload)
  useEffect(() => { offsetRef.current = f.offset; reloadRef.current = entries.reload }, [f.offset, entries.reload])
  const syncEntries = (mode: CacheSyncMode) => {
    if (mode === "resetOffset" && offsetRef.current > 0) setF((prev) => ({ ...prev, offset: 0 }))
    else if (mode === "stepBack" && offsetRef.current > 0) setF((prev) => ({ ...prev, offset: Math.max(0, prev.offset - ENTRY_PAGE_SIZE) }))
    else void reloadRef.current()
  }
  const runWrite = async (key: string, fn: () => Promise<string>, mode: CacheSyncMode = "reload") => {
    if (inFlightRef.current) return
    inFlightRef.current = true; setBusyKey(key); setActionError(null)
    try { setStatusNote(await fn()); syncEntries(mode); onMutated() }
    catch (err) { setActionError(errorMessage(err, "Cache action failed")) }
    finally { inFlightRef.current = false; setBusyKey(null) }
  }
  const canStepBack = entries.status === "ready" && entries.data.items.length === 1 && f.offset > 0
  return {
    entries, filters: f, queryDraft, setQueryDraft, busyKey, statusNote, actionError, canStepBack,
    hasFilters: f.queryFilter !== "" || f.kind !== "all" || f.category !== "all" || f.pinnedOnly,
    sweep: () => runWrite("sweep", async () => cleanupNotice(await cleanupProjectCache(projectId), "cleanup")),
    togglePin: (e: CacheEntryRecord) => void runWrite(e.entryId, async () => (await patchProjectCacheEntry(projectId, e.entryId, !e.pinned, e.kind)).pinned ? "Entry pinned" : "Entry unpinned", canStepBack && f.pinnedOnly && e.pinned ? "stepBack" : "reload"),
    afterPurge: (notice: string, mode: CacheSyncMode) => { setStatusNote(notice); setActionError(null); syncEntries(mode) },
    setFilter: (patch: Partial<EntryFilters>) => setF((prev) => ({ ...prev, ...patch, offset: 0 })),
    setOffset: (offset: number) => setF((prev) => ({ ...prev, offset })),
    resetFilters: () => { setQueryDraft(""); setF(INIT) },
  }
}
