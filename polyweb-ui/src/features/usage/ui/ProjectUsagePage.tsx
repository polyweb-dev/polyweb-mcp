import { useEffect, useRef, useState } from "react"
import { hasPermission, PROJECT_PERMISSIONS, useProjectScope, useProjects } from "@/domains/projects"
import { errorMessage } from "@/shared/api/http"
import { Button } from "@/shared/ui/button"
import { LinkButton } from "@/shared/ui/LinkButton"
import { LoadingRows } from "@/shared/ui/LoadingRows"
import { PageHeader } from "@/shared/ui/PageHeader"
import type { UsageMetric } from "../model/usageDashboard"
import { useUsageDashboard } from "../model/useUsageDashboard"
import { UsageBreakdown } from "./UsageBreakdown"
import { USAGE_CACHE_ANCHOR, UsageCacheSection } from "./UsageCacheSection"
import { UsageControls } from "./UsageControls"
import { UsageHero } from "./UsageHero"
import { UsageKpiStrip } from "./UsageKpiStrip"
import { UsageMixBars } from "./UsageMixBars"

/**
 * Usage page of the URL project: one dashboard of what the project's calls
 * cost and what the cache answered instead, over one shared time window.
 * Individual calls live in Activity, so the page links there instead of
 * repeating a second call ledger.
 */
export function ProjectUsagePage() {
  const { accountId } = useProjects()
  const { projectId, accessState } = useProjectScope()
  const access = accessState.status === "ready" ? accessState.data : null
  const canReadProviders = hasPermission(access, PROJECT_PERMISSIONS.providersRead)
  const canReadCache = hasPermission(access, PROJECT_PERMISSIONS.settingsRead)
  const canWriteCache = hasPermission(access, PROJECT_PERMISSIONS.settingsWrite)
  const dash = useUsageDashboard(accountId, projectId, { canReadProviders, canReadCache })
  const [metric, setMetric] = useState<UsageMetric>("cost")
  const usage = dash.usage.status === "ready" ? dash.usage.data : null
  const { cache, cacheState, buckets } = dash.view

  // Scroll once the usage read settles, so the dashboard above no longer shifts the
  // anchor; a failed usage read still scrolls, as the cache block renders regardless.
  const usageSettled = dash.usage.status !== "loading"
  const scrolled = useRef(false)
  useEffect(() => {
    if (!dash.focusCache || scrolled.current || !usageSettled) return
    scrolled.current = true
    document.getElementById(USAGE_CACHE_ANCHOR)?.scrollIntoView?.({ block: "start" })
  }, [dash.focusCache, usageSettled])

  return (
    <section className="flex flex-1 flex-col space-y-6">
      <PageHeader
        title="Usage"
        description="What this project's calls cost, and what the cache answered instead"
        actions={<LinkButton to={`/p/${projectId}/activity`}>See every call in Activity</LinkButton>}
      />
      <UsageControls
        window={dash.window} metric={metric} provider={dash.provider} providerOptions={dash.view.providerOptions}
        onWindowChange={dash.setWindow} onMetricChange={setMetric} onProviderChange={dash.setProvider} onRefresh={dash.refresh}
      />
      {dash.provider !== null && canReadCache && <p className="-mt-3 text-[12px] text-[var(--muted)]">Cache figures cover every provider, so they are left out while one provider is selected</p>}

      {dash.usage.status === "loading" && <LoadingRows label="Loading usage…" rows={4} />}
      {dash.usage.status === "error" && (
        <div className="space-y-3">
          <p role="alert" className="text-[13px] text-[var(--status-danger)]">Usage is unavailable: {errorMessage(dash.usage.error, "Usage unavailable")}</p>
          <Button variant="outline" size="form" onClick={dash.refresh}>Retry</Button>
        </div>
      )}
      {usage !== null && (
        <>
          <UsageHero usage={usage} buckets={buckets} metric={metric} window={dash.window} provider={dash.provider} withCache={cache !== null} />
          <UsageKpiStrip summary={usage.summary} cacheState={cacheState} />
          {cache !== null && <UsageMixBars summary={usage.summary} cache={cache} />}
          <UsageBreakdown usage={usage} buckets={buckets} withCache={cache !== null} order={dash.order} metric={metric} hourly={dash.window === "24h"} />
        </>
      )}
      <UsageCacheSection projectId={projectId} metrics={dash.cache} entriesCtrl={dash.entries} canReadCache={canReadCache} canWriteCache={canWriteCache} />
    </section>
  )
}
