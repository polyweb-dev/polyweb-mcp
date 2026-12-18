import { useCallback } from "react"
import { useSearchParams } from "react-router"
import { getProjectCacheMetrics } from "@/domains/cache"
import { getProjectOrder } from "@/domains/routing"
import { parseUsageWindow, type UsageWindow } from "@/shared/lib/usageWindow"
import { useScopedResource, type ScopedResourceState } from "@/shared/lib/useScopedResource"
import { useCacheEntries } from "./useCacheEntries"
import { ALL_PROVIDERS, dashboardView } from "./usageDashboard"
import { useProjectUsage } from "./useProjectUsage"

const readyData = <T>(resource: ScopedResourceState<T>): T | undefined => (resource.status === "ready" ? resource.data : undefined)

/**
 * Controller of the unified Usage page. `?window=` drives the usage read and
 * the cache metrics read together, so both always cover the same buckets;
 * `?provider=` narrows the usage read only, as cache metrics are project-wide.
 */
export function useUsageDashboard(accountId: string, projectId: string, access: { canReadProviders: boolean; canReadCache: boolean }) {
  const { canReadCache } = access
  const [params, setParams] = useSearchParams()
  const usageWindow = parseUsageWindow(params.get("window"))
  const provider = params.get("provider") || null
  const usage = useProjectUsage(accountId, projectId, usageWindow, provider)
  const loadOrder = useCallback((signal: AbortSignal) => getProjectOrder(projectId, signal), [projectId])
  const order = useScopedResource({ scopeKey: `usage:${accountId}:${projectId}`, load: loadOrder, enabled: access.canReadProviders })
  const loadCache = useCallback((signal: AbortSignal) => getProjectCacheMetrics(projectId, usageWindow, signal), [projectId, usageWindow])
  const cache = useScopedResource({ scopeKey: `cache-metrics:${accountId}:${projectId}:${usageWindow}`, load: loadCache, enabled: canReadCache })
  const entries = useCacheEntries(accountId, projectId, canReadCache, () => void cache.reload())
  const setParam = (key: string, value: string | null) => setParams((prev) => {
    const next = new URLSearchParams(prev)
    if (value === null) next.delete(key)
    else next.set(key, value)
    return next
  }, { replace: true })
  const orderData = readyData(order)
  return {
    window: usageWindow, provider, usage, cache, entries, order: orderData,
    view: dashboardView({ usage: readyData(usage) ?? null, cache: readyData(cache) ?? null, order: orderData, provider }),
    /** The page was opened from a pre-dashboard `?tab=cache` link. */
    focusCache: params.get("tab") === "cache",
    setWindow: (next: UsageWindow) => setParam("window", next),
    setProvider: (next: string) => setParam("provider", next === ALL_PROVIDERS ? null : next),
    refresh: () => {
      void usage.reload()
      if (!canReadCache) return
      void cache.reload()
      void entries.entries.reload()
    },
  }
}
