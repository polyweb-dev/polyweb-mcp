import { useCallback, useMemo, useState } from "react"
import {
  cleanupProjectCache,
  deleteProjectCacheEntry,
  getProjectCacheMetrics,
  getSystemCacheConfig,
  listProjectCacheEntries,
  pinProjectCacheEntry,
  purgeProjectCache,
} from "@/domains/cache"
import type {
  CacheCleanupResult,
  CacheEntriesResponse,
  CacheMetricsSnapshot,
  CachePurgeOptions,
  CacheSystemConfigResponse,
} from "@/domains/cache"
import { isConflict, isForbidden } from "@/shared/api/conflict"
import { ApiError } from "@/shared/api/http"
import { useScopedResource } from "@/shared/lib/useScopedResource"
import type { ScopedResourceState } from "@/shared/lib/useScopedResource"

export type CacheWindowHours = 24 | 168 | 720
export type CacheEntryKindFilter = "all" | "search" | "fetch"

export interface CacheMutationOutcome<T> {
  result: T | null
  error: string | null
}

export interface CacheSettingsData {
  windowHours: CacheWindowHours
  setWindowHours: (hours: CacheWindowHours) => void
  kindFilter: CacheEntryKindFilter
  setKindFilter: (kind: CacheEntryKindFilter) => void
  pinnedOnly: boolean
  setPinnedOnly: (pinned: boolean) => void
  metrics: ScopedResourceState<CacheMetricsSnapshot>
  entries: ScopedResourceState<CacheEntriesResponse>
  systemConfig: ScopedResourceState<CacheSystemConfigResponse>
  busy: boolean
  actionError: string | null
  actionNotice: string | null
  refreshAll: () => void
  runCleanup: () => Promise<CacheMutationOutcome<CacheCleanupResult>>
  runPurge: (options?: CachePurgeOptions) => Promise<CacheMutationOutcome<CacheCleanupResult>>
  togglePin: (entryId: string, pinned: boolean) => Promise<void>
  removeEntry: (entryId: string) => Promise<void>
}

function summarizeCleanup(result: CacheCleanupResult): string {
  const removed = result.expiredRemoved + result.evictedRemoved + result.purgedRemoved
  return removed === 0
    ? "Cache is already clean — no entries removed"
    : `Removed ${removed.toLocaleString("en-US")} ${removed === 1 ? "entry" : "entries"}`
}

function formatMutationError(err: unknown, fallback: string): string {
  if (isForbidden(err)) return "You do not have permission to manage cache entries for this project."
  if (isConflict(err)) return "Cache state changed in another session. Refresh and try again."
  if (err instanceof ApiError && err.message) return err.message
  return fallback
}

function useMutationState() {
  const [busy, setBusy] = useState(false)
  const [actionError, setActionError] = useState<string | null>(null)
  const [actionNotice, setActionNotice] = useState<string | null>(null)

  const exec = useCallback(
    async <T,>(
      fn: () => Promise<T>,
      toNotice: (result: T) => string,
      fallbackError: string,
      afterSuccess: () => void
    ): Promise<CacheMutationOutcome<T>> => {
      setBusy(true)
      setActionError(null)
      setActionNotice(null)
      try {
        const result = await fn()
        setActionNotice(toNotice(result))
        afterSuccess()
        return { result, error: null }
      } catch (err) {
        const message = formatMutationError(err, fallbackError)
        setActionError(message)
        return { result: null, error: message }
      } finally {
        setBusy(false)
      }
    },
    []
  )

  return useMemo(
    () => ({ busy, actionError, actionNotice, setActionError, exec }),
    [busy, actionError, actionNotice, exec]
  )
}

function useCacheResources(options: {
  accountId: string
  projectId: string
  canReadSystem: boolean
  windowHours: CacheWindowHours
  kindFilter: CacheEntryKindFilter
  pinnedOnly: boolean
}) {
  const { accountId, projectId, canReadSystem, windowHours, kindFilter, pinnedOnly } = options
  const metrics = useScopedResource({
    scopeKey: `${accountId}:${projectId}:cache-metrics:${windowHours}`,
    load: (signal) => getProjectCacheMetrics(projectId, windowHours, signal),
  })
  const entries = useScopedResource({
    scopeKey: `${accountId}:${projectId}:cache-entries:${kindFilter}:${pinnedOnly}`,
    load: (signal) =>
      listProjectCacheEntries(
        projectId,
        {
          ...(kindFilter !== "all" ? { kind: kindFilter } : {}),
          ...(pinnedOnly ? { pinnedOnly: true } : {}),
          limit: 50,
        },
        signal
      ),
  })
  const systemConfig = useScopedResource({
    scopeKey: `${accountId}:system-cache-config`,
    load: (signal) => getSystemCacheConfig(signal),
    enabled: canReadSystem,
  })
  return { metrics, entries, systemConfig }
}

/**
 * Loads project cache metrics, inspectable entries, and system cache infrastructure
 * config, exposing mutation actions with scoped reloads and preserved API errors.
 */
export function useCacheSettingsData(options: {
  accountId: string
  projectId: string
  canReadSystem: boolean
}): CacheSettingsData {
  const { accountId, projectId, canReadSystem } = options
  const [windowHours, setWindowHours] = useState<CacheWindowHours>(24)
  const [kindFilter, setKindFilter] = useState<CacheEntryKindFilter>("all")
  const [pinnedOnly, setPinnedOnly] = useState(false)
  const { metrics, entries, systemConfig } = useCacheResources({
    accountId,
    projectId,
    canReadSystem,
    windowHours,
    kindFilter,
    pinnedOnly,
  })

  const refreshMetricsAndEntries = useCallback(() => {
    void metrics.reload()
    void entries.reload()
  }, [metrics, entries])

  const refreshEntriesOnly = useCallback(() => {
    void entries.reload()
  }, [entries])

  const mut = useMutationState()

  const refreshAll = useCallback(() => {
    mut.setActionError(null)
    refreshMetricsAndEntries()
    if (canReadSystem) void systemConfig.reload()
  }, [mut, refreshMetricsAndEntries, systemConfig, canReadSystem])

  const runCleanup = useCallback(
    () => mut.exec(() => cleanupProjectCache(projectId), summarizeCleanup, "Cache cleanup failed. Try again.", refreshMetricsAndEntries),
    [mut, projectId, refreshMetricsAndEntries]
  )
  const runPurge = useCallback(
    (purgeOptions: CachePurgeOptions = {}) =>
      mut.exec(() => purgeProjectCache(projectId, purgeOptions), summarizeCleanup, "Cache purge failed. Try again.", refreshMetricsAndEntries),
    [mut, projectId, refreshMetricsAndEntries]
  )
  const togglePin = useCallback(
    async (entryId: string, pinned: boolean) => {
      await mut.exec(
        () => pinProjectCacheEntry(projectId, entryId, pinned),
        () => (pinned ? "Entry pinned to protect it from eviction" : "Entry unpinned"),
        "Could not update pin state.",
        refreshEntriesOnly
      )
    },
    [mut, projectId, refreshEntriesOnly]
  )
  const removeEntry = useCallback(
    async (entryId: string) => {
      await mut.exec(
        () => deleteProjectCacheEntry(projectId, entryId),
        () => "Cached entry deleted",
        "Could not delete cached entry.",
        refreshMetricsAndEntries
      )
    },
    [mut, projectId, refreshMetricsAndEntries]
  )

  return {
    windowHours,
    setWindowHours,
    kindFilter,
    setKindFilter,
    pinnedOnly,
    setPinnedOnly,
    metrics,
    entries,
    systemConfig,
    busy: mut.busy,
    actionError: mut.actionError,
    actionNotice: mut.actionNotice,
    refreshAll,
    runCleanup,
    runPurge,
    togglePin,
    removeEntry,
  }
}
