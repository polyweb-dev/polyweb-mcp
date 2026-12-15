import { useCallback } from "react"
import { useSearchParams } from "react-router"
import { hasPermission, PROJECT_PERMISSIONS, useProjectScope, useProjects } from "@/domains/projects"
import { getProjectOrder } from "@/domains/routing"
import { errorMessage } from "@/shared/api/http"
import { useScopedResource } from "@/shared/lib/useScopedResource"
import { Button } from "@/shared/ui/button"
import { LinkButton } from "@/shared/ui/LinkButton"
import { PageHeader } from "@/shared/ui/PageHeader"
import { PillTabs } from "@/shared/ui/PillTabs"
import { PillTabsList } from "@/shared/ui/PillTabsList"
import { PillTabsPanel } from "@/shared/ui/PillTabsPanel"
import { Section } from "@/shared/ui/Section"
import { useProjectUsage } from "../model/useProjectUsage"
import { ProjectCacheTab } from "./ProjectCacheTab"
import { UsageTotalsTable } from "./UsageTotalsTable"

const USAGE_TABS = [{ value: "totals", label: "Provider totals" }, { value: "cache", label: "Cache" }] as const

/**
 * Usage page of the URL project: calls and metered units per provider and
 * operation since the ledger began. Individual calls live in Activity, so
 * the page links there instead of repeating a second call ledger.
 */
export function ProjectUsagePage() {
  const { accountId } = useProjects()
  const { projectId, accessState } = useProjectScope()
  const [searchParams, setSearchParams] = useSearchParams()
  const activeTab = searchParams.get("tab") === "cache" ? "cache" : "totals"
  const usage = useProjectUsage(accountId, projectId)
  const access = accessState.status === "ready" ? accessState.data : null
  const canReadProviders = hasPermission(access, PROJECT_PERMISSIONS.providersRead)
  const canReadCache = hasPermission(access, PROJECT_PERMISSIONS.settingsRead)
  const canWriteCache = hasPermission(access, PROJECT_PERMISSIONS.settingsWrite)
  const loadOrder = useCallback((signal: AbortSignal) => getProjectOrder(projectId, signal), [projectId])
  const order = useScopedResource({ scopeKey: `usage:${accountId}:${projectId}`, load: loadOrder, enabled: canReadProviders })

  const handleTabChange = (next: string) => {
    setSearchParams((prev) => {
      const params = new URLSearchParams(prev)
      if (next === "cache") params.set("tab", "cache")
      else params.delete("tab")
      return params
    }, { replace: true })
  }

  return (
    <section className="flex flex-1 flex-col space-y-6">
      <PageHeader
        title="Usage"
        description="What this project's calls used, per provider"
        actions={
          <LinkButton
            to={`/p/${projectId}/activity`}
          >
            See every call in Activity
          </LinkButton>
        }
      />

      <PillTabs options={USAGE_TABS} ariaLabel="Project usage views" idPrefix="project-usage" value={activeTab} onValueChange={handleTabChange} className="gap-6">
        <PillTabsList />
        <PillTabsPanel value="totals">
          {usage.status === "loading" && (
            <p role="status" className="text-[13px] text-[var(--muted)]">
              Loading usage…
            </p>
          )}

          {usage.status === "error" && (
            <div className="space-y-3">
              <p role="alert" className="text-[13px]" style={{ color: "var(--status-danger)" }}>
                Usage is unavailable: {errorMessage(usage.error, "Usage unavailable")}
              </p>
              <Button variant="outline" size="form" onClick={() => void usage.reload()}>
                Retry
              </Button>
            </div>
          )}

          {usage.status === "ready" && (
            <Section title="Totals by provider" description="All time">
              <UsageTotalsTable totals={usage.data.totals} order={order.status === "ready" ? order.data : undefined} />
            </Section>
          )}
        </PillTabsPanel>
        <PillTabsPanel value="cache">
          {activeTab === "cache" && <ProjectCacheTab key={`${accountId}:${projectId}`} accountId={accountId} projectId={projectId} canReadCache={canReadCache} canWriteCache={canWriteCache} initialWindow={searchParams.get("window")} />}
        </PillTabsPanel>
      </PillTabs>
    </section>
  )
}
