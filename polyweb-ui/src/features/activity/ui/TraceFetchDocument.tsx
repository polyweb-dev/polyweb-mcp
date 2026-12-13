import type { TraceFetchOutput } from "@/domains/activity"
import { formatCacheAge, isCacheHitTier } from "@/shared/lib/cacheProvenance"
import { CacheTierBadge } from "@/shared/ui/CacheTierBadge"
import type { TraceCacheContext } from "../model/traceResultPresentation"

export interface TraceFetchDocumentProps {
  output: TraceFetchOutput
  input: string | null
  traceCache?: TraceCacheContext
}

function fetchCacheView(output: TraceFetchOutput, traceCache: TraceCacheContext = {}) {
  const tier = output.cacheHitTier ?? traceCache.tier
  if (!tier || !isCacheHitTier(tier)) return null
  const ageSeconds = output.cacheAgeSeconds ?? traceCache.ageSeconds
  const cachedAt = output.cachedAt ?? traceCache.cachedAt
  return {
    tier,
    cachedAt,
    ageLabel: ageSeconds !== undefined || cachedAt !== undefined ? formatCacheAge(ageSeconds, cachedAt) : null,
  }
}

/** The stored document fills the Results pane and scrolls with its parent. */
export function TraceFetchDocument({ output, input, traceCache }: TraceFetchDocumentProps) {
  const cache = fetchCacheView(output, traceCache)
  return (
    <article className="min-w-0 space-y-2 pb-2">
      <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1">
        <h3 className="min-w-0 text-[14px] font-medium leading-snug text-[var(--text-strong)] [overflow-wrap:anywhere]">
          {output.title ?? output.url}
        </h3>
        {cache !== null && <CacheTierBadge tier={cache.tier} className="shrink-0" />}
      </div>
      {output.url !== input && <p className="mono text-[12px] text-[var(--muted)] [overflow-wrap:anywhere]">{output.url}</p>}
      <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[12px] text-[var(--muted)] tnum">
        <span>{output.contentLength.toLocaleString("en-US")} {output.contentLength === 1 ? "character" : "characters"}</span>
        {output.truncated && <span>Truncated by the request limit</span>}
        {cache?.ageLabel && <span title={cache.cachedAt}>Age {cache.ageLabel}</span>}
      </div>
      <div className="max-h-[60vh] min-w-0 overflow-auto rounded border border-[var(--border-subtle)] bg-[var(--elevated)] p-3">
        <pre className="mono min-w-0 text-[12px] leading-relaxed whitespace-pre-wrap text-[var(--text)] [overflow-wrap:anywhere]">{output.content}</pre>
      </div>
    </article>
  )
}
