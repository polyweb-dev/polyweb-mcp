import { useState } from "react"
import { hasPermission, PROJECT_PERMISSIONS, useProjectScope, useProjects } from "@/domains/projects"
import { errorMessage } from "@/shared/api/http"
import { USAGE_WINDOW_LABELS } from "@/shared/lib/usageWindow"
import { Button } from "@/shared/ui/button"
import { LinkButton } from "@/shared/ui/LinkButton"
import { LoadingRows } from "@/shared/ui/LoadingRows"
import { PageHeader } from "@/shared/ui/PageHeader"
import { PillTabs } from "@/shared/ui/PillTabs"
import { PillTabsList } from "@/shared/ui/PillTabsList"
import { PillTabsPanel } from "@/shared/ui/PillTabsPanel"
import { Section } from "@/shared/ui/Section"
import type { UsageMetric } from "../model/usageDashboard"
import { useUsageDashboard } from "../model/useUsageDashboard"
import { ProjectCacheTab } from "./ProjectCacheTab"
import { UsageControls } from "./UsageControls"
import { UsageHero } from "./UsageHero"
import { UsageKpiStrip } from "./UsageKpiStrip"
import { UsageMixBars } from "./UsageMixBars"
import { UsageTotalsTable } from "./UsageTotalsTable"

const USAGE_TABS = [{ value: "totals", label: "Provider totals" }, { value: "cache", label: "Cache" }] as const

/**
 * Usage page of the URL project: windowed headline, timeline, KPIs, and spend/traffic
 * mix per provider and operation. Individual calls live in Activity, so the page links
 * there instead of repeating a second call ledger.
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
  const { cache, cacheState, buckets } = dash.view

  return (
    <section className="flex flex-1 flex-col space-y-6">
      <PageHeader
        title="Usage"
        description="What this project's calls used, per provider"
        actions={
          <LinkButton to={`/p/${projectId}/activity`}>
            See every call in Activity
          </LinkButton>
        }
      />

      <PillTabs options={USAGE_TABS} ariaLabel="Project usage views" idPrefix="project-usage" value={dash.tab} onValueChange={dash.setTab} className="gap-6">
        <PillTabsList />
        <PillTabsPanel value="totals" className="space-y-6">
          <UsageControls
            window={dash.window} metric={metric} provider={dash.provider} providerOptions={dash.view.providerOptions}
            onWindowChange={dash.setWindow} onMetricChange={setMetric} onProviderChange={dash.setProvider} onRefresh={dash.refresh}
          />
          {dash.provider !== null && canReadCache && (
            <p className="-mt-3 text-[12px] text-[var(--muted)]">Cache figures cover every provider, so they are left out while one provider is selected</p>
          )}

          {dash.usage.status === "loading" && <LoadingRows label="Loading usage…" rows={4} />}

          {dash.usage.status === "error" && (
            <div className="space-y-3">
              <p role="alert" className="text-[13px] text-[var(--status-danger)]">
                Usage is unavailable: {errorMessage(dash.usage.error, "Usage unavailable")}
              </p>
              <Button variant="outline" size="form" onClick={dash.refresh}>
                Retry
              </Button>
            </div>
          )}

          {dash.usage.status === "ready" && (
            <>
              <UsageHero usage={dash.usage.data} buckets={buckets} metric={metric} window={dash.window} provider={dash.provider} withCache={cache !== null} />
              <UsageKpiStrip summary={dash.usage.data.summary} cacheState={cacheState} />
              {cache !== null && <UsageMixBars summary={dash.usage.data.summary} cache={cache} />}
              <Section title="Totals by provider" description={USAGE_WINDOW_LABELS[dash.window]}>
                <UsageTotalsTable totals={dash.usage.data.totals} order={dash.order} />
              </Section>
            </>
          )}
        </PillTabsPanel>
        <PillTabsPanel value="cache">
          {dash.tab === "cache" && (
            <ProjectCacheTab
              key={`${accountId}:${projectId}`}
              accountId={accountId}
              projectId={projectId}
              canReadCache={canReadCache}
              canWriteCache={canWriteCache}
              initialWindow={dash.window}
            />
          )}
        </PillTabsPanel>
      </PillTabs>
    </section>
  )
}
