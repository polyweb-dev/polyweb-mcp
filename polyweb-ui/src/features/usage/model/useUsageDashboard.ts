import { useCallback } from "react"
import { useSearchParams } from "react-router"
import { getProjectCacheMetrics, type CacheMetricsSnapshot } from "@/domains/cache"
import { getProjectOrder } from "@/domains/routing"
import { parseUsageWindow, type UsageWindow } from "@/shared/lib/usageWindow"
import { useScopedResource, type ScopedResourceState } from "@/shared/lib/useScopedResource"
import { ALL_PROVIDERS, dashboardView, type UsageCacheState } from "./usageDashboard"
import { useProjectUsage } from "./useProjectUsage"

const readyData = <T>(resource: ScopedResourceState<T>): T | undefined => (resource.status === "ready" ? resource.data : undefined)

function normalizeProvider(raw: string | null): string | null {
  const trimmed = raw?.trim() ?? ""
  return trimmed === "" || trimmed === ALL_PROVIDERS ? null : trimmed
}

function toCacheState(resource: ScopedResourceState<CacheMetricsSnapshot>, enabled: boolean): UsageCacheState {
  if (!enabled || resource.status === "error") return { status: "omitted" }
  return resource.status === "ready" ? { status: "ready", data: resource.data } : { status: "loading" }
}

/**
 * Controller of the Usage page. `?window=` drives the usage read and the cache
 * metrics read together; `?provider=` narrows the usage read only, as cache
 * metrics are project-wide.
 */
export function useUsageDashboard(accountId: string, projectId: string, access: { canReadProviders: boolean; canReadCache: boolean }) {
  const { canReadCache } = access
  const [params, setParams] = useSearchParams()
  const usageWindow = parseUsageWindow(params.get("window"))
  const provider = normalizeProvider(params.get("provider"))
  const tab = params.get("tab") === "cache" ? "cache" : "totals"
  const usage = useProjectUsage(accountId, projectId, usageWindow, provider)
  const loadOrder = useCallback((signal: AbortSignal) => getProjectOrder(projectId, signal), [projectId])
  const order = useScopedResource({ scopeKey: `usage:${accountId}:${projectId}`, load: loadOrder, enabled: access.canReadProviders })
  const cacheEnabled = canReadCache && tab === "totals"
  const loadCache = useCallback((signal: AbortSignal) => getProjectCacheMetrics(projectId, usageWindow, signal), [projectId, usageWindow])
  const cache = useScopedResource({ scopeKey: `cache-metrics:${accountId}:${projectId}:${usageWindow}`, load: loadCache, enabled: cacheEnabled })
  const setParam = (key: string, value: string | null) => setParams((prev) => {
    const next = new URLSearchParams(prev)
    if (value === null) next.delete(key)
    else next.set(key, value)
    return next
  }, { replace: true })
  const orderData = readyData(order)
  return {
    window: usageWindow, provider, tab, usage, order: orderData,
    view: dashboardView({ usage: readyData(usage) ?? null, cache: toCacheState(cache, cacheEnabled), order: orderData, provider }),
    setWindow: (next: UsageWindow) => setParam("window", next),
    setProvider: (next: string) => setParam("provider", next === ALL_PROVIDERS ? null : next),
    setTab: (next: string) => setParam("tab", next === "cache" ? "cache" : null),
    refresh: () => {
      void usage.reload()
      if (cacheEnabled) void cache.reload()
    },
  }
}
