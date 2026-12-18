import { useCallback } from "react"
import { useSearchParams } from "react-router"
import { getProjectCacheMetrics } from "@/domains/cache"
import { getProjectOrder } from "@/domains/routing"
import { parseUsageWindow, type UsageWindow } from "@/shared/lib/usageWindow"
import { useScopedResource, type ScopedResourceState } from "@/shared/lib/useScopedResource"
import { ALL_PROVIDERS, dashboardView } from "./usageDashboard"
import { useProjectUsage } from "./useProjectUsage"

const readyData = <T>(resource: ScopedResourceState<T>): T | undefined => (resource.status === "ready" ? resource.data : undefined)

/**
 * Controller of the Usage page. `?window=` drives the usage read and the cache
 * metrics read together; `?provider=` narrows the usage read only, as cache
 * metrics are project-wide.
 */
export function useUsageDashboard(accountId: string, projectId: string, access: { canReadProviders: boolean; canReadCache: boolean }) {
  const { canReadCache } = access
  const [params, setParams] = useSearchParams()
  const rawWindow = params.get("window")
  const usageWindow = parseUsageWindow(rawWindow)
  const provider = params.get("provider") || null
  const tab = params.get("tab") === "cache" ? "cache" : "totals"
  const usage = useProjectUsage(accountId, projectId, usageWindow, provider)
  const loadOrder = useCallback((signal: AbortSignal) => getProjectOrder(projectId, signal), [projectId])
  const order = useScopedResource({ scopeKey: `usage:${accountId}:${projectId}`, load: loadOrder, enabled: access.canReadProviders })
  const loadCache = useCallback((signal: AbortSignal) => getProjectCacheMetrics(projectId, usageWindow, signal), [projectId, usageWindow])
  const cache = useScopedResource({ scopeKey: `cache-metrics:${accountId}:${projectId}:${usageWindow}`, load: loadCache, enabled: canReadCache && tab === "totals" })
  const setParam = (key: string, value: string | null) => setParams((prev) => {
    const next = new URLSearchParams(prev)
    if (value === null) next.delete(key)
    else next.set(key, value)
    return next
  }, { replace: true })
  const orderData = readyData(order)
  return {
    window: usageWindow, rawWindow, provider, tab, usage, order: orderData,
    view: dashboardView({ usage: readyData(usage) ?? null, cache: readyData(cache) ?? null, order: orderData, provider }),
    setWindow: (next: UsageWindow) => setParam("window", next),
    setProvider: (next: string) => setParam("provider", next === ALL_PROVIDERS ? null : next),
    setTab: (next: string) => setParam("tab", next === "cache" ? "cache" : null),
    refresh: () => {
      void usage.reload()
      if (canReadCache && tab === "totals") void cache.reload()
    },
  }
}
