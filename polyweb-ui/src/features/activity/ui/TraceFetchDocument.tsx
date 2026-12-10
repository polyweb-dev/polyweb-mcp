import type { TraceFetchOutput } from "@/domains/activity"
import {
  cacheTierBadgeClass,
  cacheTierTone,
  formatCacheAge,
  formatCacheTierDetail,
  formatCacheTierLabel,
  isCacheHitTier,
} from "@/domains/cache"
import { Tag } from "@/shared/ui/Tag"

function fetchCacheTag(tier: string | null | undefined) {
  if (!tier) return null
  const label = isCacheHitTier(tier)
    ? `${formatCacheTierLabel(tier)} cache`
    : formatCacheTierLabel(tier)
  return (
    <Tag
      tone={cacheTierTone(tier)}
      title={formatCacheTierDetail(tier)}
      className={cacheTierBadgeClass(tier)}
    >
      {label}
    </Tag>
  )
}

function fetchCacheAgeSuffix(output: TraceFetchOutput): string {
  if (!isCacheHitTier(output.cacheHitTier)) return ""
  if (output.cacheAgeSeconds == null && !output.cachedAt) return ""
  return ` · Cached ${formatCacheAge(output.cacheAgeSeconds, output.cachedAt)}`
}

/** The stored document fills the Results pane and scrolls with its parent. */
export function TraceFetchDocument({ output, input }: { output: TraceFetchOutput; input: string | null }) {
  return (
    <article className="min-w-0 space-y-2 pb-2">
      <div className="flex flex-wrap items-center gap-2">
        <h3 className="text-[14px] font-medium leading-snug text-[var(--text-strong)] [overflow-wrap:anywhere]">
          {output.title ?? output.url}
        </h3>
        {fetchCacheTag(output.cacheHitTier)}
      </div>
      {output.url !== input && <p className="mono text-[12px] text-[var(--muted)] [overflow-wrap:anywhere]">{output.url}</p>}
      <p className="text-[11px] text-[var(--muted)] tnum">
        {output.contentLength.toLocaleString("en-US")} {output.contentLength === 1 ? "character" : "characters"}
        {output.truncated ? " · Truncated by the request limit" : ""}
        {fetchCacheAgeSuffix(output)}
      </p>
      <div className="max-h-[60vh] min-w-0 overflow-auto rounded border border-[var(--border-subtle)] bg-[var(--elevated)] p-3">
        <pre className="mono min-w-0 text-[12px] leading-relaxed whitespace-pre-wrap text-[var(--text)] [overflow-wrap:anywhere]">{output.content}</pre>
      </div>
    </article>
  )
}
