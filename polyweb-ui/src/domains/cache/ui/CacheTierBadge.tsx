import {
  cacheTierTone,
  formatCacheTierDetail,
  formatCacheTierLabel,
  isCacheHitTier,
} from "../model/formatters"
import type { CacheHitTier } from "../model/types"
import { Tag } from "@/shared/ui/Tag"

export interface CacheTierBadgeProps {
  tier: CacheHitTier | string
  /** Append " cache" on hit tiers (e.g. "Exact cache", "Hybrid cache"). */
  withCacheWord?: boolean
  /** Optional suffix text appended inside the badge (e.g. " · 98%"). */
  suffix?: string
  /** Tooltip override; defaults to the tier's operator explanation. */
  title?: string
}

/**
 * Shared cache-layer pill used across Playground and Activity.
 * Uses Tag's semantic tones without `!important` utility overrides.
 */
export function CacheTierBadge({
  tier,
  withCacheWord = false,
  suffix = "",
  title,
}: CacheTierBadgeProps) {
  const base = formatCacheTierLabel(tier)
  const label = withCacheWord && isCacheHitTier(tier) ? `${base} cache` : base
  return (
    <Tag tone={cacheTierTone(tier)} title={title ?? formatCacheTierDetail(tier)}>
      {label}
      {suffix}
    </Tag>
  )
}
