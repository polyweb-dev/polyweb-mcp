import { useCallback } from "react"
import { Sparkles } from "lucide-react"
import { Link } from "react-router"
import { getProjectCacheMetrics } from "@/domains/cache"
import { formatCacheSavingsUsd } from "@/shared/lib/cacheProvenance"
import { useScopedResource } from "@/shared/lib/useScopedResource"

/** The headline covers the last 30 days (the longest cache metrics window). */
const WINDOW_HOURS = 720

/**
 * "Polyweb saved you $X" on the project overview: spend the cache avoided in
 * the last 30 days, as the cache metrics report it, with the provider calls
 * it avoided. Only cache savings count, so the figure is never a guess about
 * free providers or fallbacks. Hidden until there is something saved.
 */
export function CacheSavingsHeadline({ accountId, projectId, enabled, canViewUsage }: {
  accountId: string
  projectId: string
  /** Cache metrics need settings.read on the project. */
  enabled: boolean
  /** The Usage page needs usage.read; without it the details link is left out. */
  canViewUsage: boolean
}) {
  const load = useCallback((signal: AbortSignal) => getProjectCacheMetrics(projectId, WINDOW_HOURS, signal), [projectId])
  const metrics = useScopedResource({ scopeKey: `savings:${accountId}:${projectId}`, load, enabled })
  if (metrics.status !== "ready" || metrics.data.estimatedSavingsUsd <= 0) return null
  const { estimatedSavingsUsd, quotaCallsAvoided, speedupFactor } = metrics.data
  const facts = [
    quotaCallsAvoided > 0 ? `${quotaCallsAvoided.toLocaleString("en-US")} provider ${quotaCallsAvoided === 1 ? "call" : "calls"} avoided` : null,
    speedupFactor !== null && speedupFactor > 1 ? `cached answers ${speedupFactor.toFixed(1)}× faster` : null,
  ].filter((fact): fact is string => fact !== null)
  return (
    <section aria-label="Savings" className="fs-panel flex flex-wrap items-center justify-between gap-3 px-4 py-3">
      <p className="flex items-center gap-2.5 text-[14px] text-[var(--text-strong)]">
        <Sparkles aria-hidden="true" className="size-4 text-[var(--accent-seafoam)]" />
        <span>
          The cache saved this project{" "}
          <strong className="font-semibold text-[var(--accent-seafoam)]">{formatCacheSavingsUsd(estimatedSavingsUsd)}</strong>
          {" "}in the last 30 days
          {facts.length > 0 && <span className="text-[var(--muted)]"> · {facts.join(" · ")}</span>}
        </span>
      </p>
      {canViewUsage && <Link to={`/p/${projectId}/usage?tab=cache&window=30d`} className="fs-link text-[13px]">See cache details</Link>}
    </section>
  )
}
