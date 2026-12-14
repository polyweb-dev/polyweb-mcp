import { useCallback } from "react"
import { AlertTriangle } from "lucide-react"
import { Link } from "react-router"
import { listProjectPools } from "@/domains/projects"
import { providerTypeName } from "@/domains/providers"
import { useScopedResource } from "@/shared/lib/useScopedResource"
import { budgetWarningText, budgetWarnings } from "../model/budgetWarnings"

/**
 * Warns on the overview when a key of this project has spent 80% or more of
 * its budget, before calls start to fail over. It reads the project's keys
 * and their budgets as the Providers page does; nothing shows below 80%.
 */
export function BudgetWarnings({ accountId, projectId, enabled }: { accountId: string; projectId: string; enabled: boolean }) {
  const load = useCallback((signal: AbortSignal) => listProjectPools(projectId, signal), [projectId])
  const pools = useScopedResource({ scopeKey: `budget-warnings:${accountId}:${projectId}`, load, enabled })
  const warnings = pools.status === "ready" ? budgetWarnings(pools.data) : []
  if (warnings.length === 0) return null
  return (
    <section aria-label="Budget warnings" className="space-y-1.5 rounded-lg border border-[var(--status-warning)]/40 bg-[var(--surface)] px-4 py-3 text-[13px]">
      {warnings.map((warning) => (
        <p key={warning.poolId} className="flex items-center gap-2 text-[var(--text-strong)]">
          <AlertTriangle aria-hidden="true" className="size-4 shrink-0 text-[var(--status-warning)]" />
          {budgetWarningText(warning, providerTypeName(warning.providerType))}
        </p>
      ))}
      <Link to={`/p/${projectId}/providers`} className="fs-link">Review limits</Link>
    </section>
  )
}
