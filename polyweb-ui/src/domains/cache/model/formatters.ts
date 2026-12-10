/**
 * Pure formatting and label helpers for cache provenance badges, ages, and metrics.
 */
import type { TagTone } from "@/shared/ui/Tag"
import type { CacheHitTier, CacheVolatilityTier } from "./types"

const HIT_TIERS = new Set<string>([
  "exact",
  "semantic",
  "bm25",
  "hybrid",
  "url",
  "stale_while_revalidate",
])

export function isCacheHitTier(tier: string | null | undefined): boolean {
  return typeof tier === "string" && HIT_TIERS.has(tier)
}

export function formatCacheTierLabel(tier: CacheHitTier | string): string {
  switch (tier) {
    case "exact":
      return "L1 exact"
    case "semantic":
      return "L2 semantic"
    case "bm25":
      return "BM25"
    case "hybrid":
      return "Hybrid"
    case "url":
      return "L3 URL"
    case "stale_while_revalidate":
      return "Stale cache"
    case "bypass":
      return "Bypassed"
    default:
      return "Live"
  }
}

export function formatCacheTierShort(tier: CacheHitTier | string): string {
  switch (tier) {
    case "exact":
      return "L1"
    case "semantic":
      return "L2"
    case "bm25":
      return "BM25"
    case "hybrid":
      return "Hybrid"
    case "url":
      return "URL"
    case "stale_while_revalidate":
      return "SWR"
    default:
      return "Live"
  }
}

export function cacheTierTone(tier: CacheHitTier | string | null | undefined): TagTone {
  switch (tier) {
    case "exact":
    case "url":
      return "success"
    case "semantic":
    case "hybrid":
    case "bm25":
      return "accent"
    case "stale_while_revalidate":
      return "warning"
    default:
      return "neutral"
  }
}

export function formatCacheAge(
  ageSeconds: number | null | undefined,
  cachedAt?: string | null
): string {
  let seconds = ageSeconds
  if (seconds === undefined || seconds === null) {
    if (!cachedAt) return "—"
    const parsed = Date.parse(cachedAt)
    if (Number.isNaN(parsed)) return "—"
    seconds = Math.max(0, Math.floor((Date.now() - parsed) / 1000))
  }
  if (seconds < 5) return "just now"
  if (seconds < 60) return `${seconds}s ago`
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`
  if (seconds < 86400) {
    const h = Math.floor(seconds / 3600)
    const m = Math.floor((seconds % 3600) / 60)
    return m > 0 ? `${h}h ${m}m ago` : `${h}h ago`
  }
  const d = Math.floor(seconds / 86400)
  return `${d}d ago`
}

export function formatDurationSeconds(seconds: number): string {
  if (seconds <= 0) return "Off"
  if (seconds < 60) return `${seconds}s`
  if (seconds < 3600) return `${Math.round(seconds / 60)}m`
  if (seconds < 86400) return `${Math.round(seconds / 3600)}h`
  return `${Math.round(seconds / 86400)}d`
}

export function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  if (bytes < 1024 * 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
  return `${(bytes / (1024 * 1024 * 1024)).toFixed(2)} GB`
}

export function formatUsdSavings(usd: number | null | undefined): string {
  if (usd === undefined || usd === null || Number.isNaN(usd)) return "$0.00"
  if (usd === 0) return "$0.00"
  if (usd < 0.01) return `$${usd.toFixed(4)}`
  return `$${usd.toFixed(2)}`
}

export function formatPercent(ratio: number): string {
  return `${(Math.max(0, Math.min(1, ratio)) * 100).toFixed(1)}%`
}

export function categoryLabel(category: CacheVolatilityTier | string): string {
  switch (category) {
    case "evergreen":
      return "Evergreen"
    case "semi_static":
      return "Semi-static"
    case "dynamic":
      return "Dynamic"
    case "realtime":
      return "Realtime"
    default:
      return category
  }
}

export function categoryTone(category: CacheVolatilityTier | string): TagTone {
  switch (category) {
    case "evergreen":
      return "success"
    case "semi_static":
      return "accent"
    case "dynamic":
      return "warning"
    case "realtime":
      return "danger"
    default:
      return "neutral"
  }
}
