import { cn } from "cn"
import { formatBypassReason, formatCacheTierDetail, formatCacheTierLabel, formatSimilarityPercent, isCacheHitTier, type CacheHitTier } from "@/shared/lib/cacheProvenance"
import { Tag } from "./Tag"

export interface CacheTierBadgeProps {
  tier: CacheHitTier | string
  bypassReason?: string
  similarity?: number
  title?: string
  className?: string
}

/** Quiet Carbon Black provenance badge: subtle seafoam on hits, neutral on live/bypass. */
export function CacheTierBadge({ tier, bypassReason, similarity, title, className }: CacheTierBadgeProps) {
  const base = formatCacheTierLabel(tier, bypassReason)
  const pct = formatSimilarityPercent(similarity)
  const tooltip = formatBypassReason(bypassReason) ?? title ?? formatCacheTierDetail(tier)
  return (
    <Tag tone={isCacheHitTier(tier) ? "seafoam" : "neutral"} title={tooltip} className={cn("tnum", className)}>
      {pct ? `${base} ${pct}` : base}
    </Tag>
  )
}
