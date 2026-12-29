import { useCallback } from "react"
import { Sparkles } from "lucide-react"
import { Link } from "react-router"
import { getProjectCacheMetrics } from "@/domains/cache"
import { formatCacheSavingsUsd } from "@/shared/lib/cacheProvenance"
import { useScopedResource } from "@/shared/lib/useScopedResource"


/**
 * "Polyweb saved you $X" on the project overview: spend the cache avoided in
 * the last 30 days, as the cache metrics report it, with the provider calls
 * it avoided. Only cache savings count, so the figure is never a guess about
 * free providers or fallbacks. Hidden until there is something saved.
 */
function headlineFacts(calls: number, unpriced: number, speedup: number | null): string[] {
  return [
    calls > 0 ? `${calls.toLocaleString("en-US")} provider ${calls === 1 ? "call" : "calls"} avoided` : null,
    unpriced > 0 ? `${unpriced.toLocaleString("en-US")} unpriced` : null,
    speedup !== null && speedup > 1 ? `cached answers ${speedup.toFixed(1)}× faster` : null,
  ].filter((fact): fact is string => fact !== null)
}

export function CacheSavingsHeadline({ accountId, projectId, enabled, canViewUsage }: {
  accountId: string
  projectId: string
  /** Cache metrics need settings.read on the project. */
  enabled: boolean
  /** The Usage page needs usage.read; without it the details link is left out. */
  canViewUsage: boolean
}) {
  const load = useCallback((signal: AbortSignal) => getProjectCacheMetrics(projectId, "30d", signal), [projectId])
  const metrics = useScopedResource({ scopeKey: `savings:${accountId}:${projectId}`, load, enabled })
  if (metrics.status !== "ready" || metrics.data.estimatedSavingsUsd <= 0) return null
  const { estimatedSavingsUsd, quotaCallsAvoided, speedupFactor, unpricedHits } = metrics.data
  const facts = headlineFacts(quotaCallsAvoided, unpricedHits ?? 0, speedupFactor)
  return (
    <section aria-label="Estimated savings" className="fs-panel flex flex-wrap items-center justify-between gap-3 px-4 py-3">
      <p className="flex items-center gap-2.5 text-[14px] text-[var(--text-strong)]">
        <Sparkles aria-hidden="true" className="size-4 text-[var(--accent-seafoam)]" />
        <span>
          Estimated{" "}
          <strong className="font-semibold text-[var(--accent-seafoam)]" title="Estimated upstream spend avoided from provider rates; not an actual invoice reduction">
            <span aria-hidden="true">~</span><span>{formatCacheSavingsUsd(estimatedSavingsUsd)}</span>
          </strong>
          {" "}in avoided provider spend over the last 30 days
          {facts.length > 0 && <span className="text-[var(--muted)]"> · {facts.join(" · ")}</span>}
          <span className="text-[var(--muted)]"> · Not an invoice reduction</span>
        </span>
      </p>
      {canViewUsage && <Link to={`/p/${projectId}/usage?window=30d#usage-cache`} className="fs-link text-[13px]">See cache details</Link>}
    </section>
  )
}
