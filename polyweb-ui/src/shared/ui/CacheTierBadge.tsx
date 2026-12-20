import { cn } from "cn"
import { formatBypassReason, formatCacheTierDetail, formatCacheTierLabel, formatSimilarityPercent, isCacheHitTier, type CacheHitTier } from "@/shared/lib/cacheProvenance"
import { Tag } from "./Tag"

export interface CacheTierBadgeProps {
  tier: CacheHitTier | string
  variant?: "badge" | "value"
  bypassReason?: string
  similarity?: number
  title?: string
  className?: string
}

/** Quiet Carbon Black provenance label: Tag pill next to titles (`badge`) or plain inline text in key-value rows (`value`). */
export function CacheTierBadge({ tier, variant = "badge", bypassReason, similarity, title, className }: CacheTierBadgeProps) {
  const base = formatCacheTierLabel(tier, bypassReason)
  const pct = formatSimilarityPercent(similarity)
  const label = pct ? `${base} ${pct}` : base
  const tooltip = formatBypassReason(bypassReason) ?? title ?? formatCacheTierDetail(tier)
  const isHit = isCacheHitTier(tier)
  if (variant === "value") {
    return (
      <span
        title={tooltip}
        className={cn(
          "tnum whitespace-nowrap",
          isHit ? "font-medium text-[var(--accent-seafoam)]" : "text-[var(--text-strong)]",
          className
        )}
      >
        {label}
      </span>
    )
  }
  return (
    <Tag tone={isHit ? "seafoam" : "neutral"} title={tooltip} className={cn("tnum", className)}>
      {label}
    </Tag>
  )
}
