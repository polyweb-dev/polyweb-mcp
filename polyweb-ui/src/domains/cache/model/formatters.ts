/**
 * Pure formatting and label helpers for cache provenance badges, ages, and metrics.
 * Uses one consistent operator vocabulary (Exact · URL · Semantic · Hybrid · Keyword · Live)
 * while keeping internal labels (L1/L2/L3, RRF, BM25) in tooltips.
 */
import type { TagTone } from "@/shared/ui/Tag"
import type { CacheHitTier, CacheVolatilityTier } from "./types"

const HIT_TIERS = new Set<string>(["exact", "semantic", "bm25", "hybrid", "url"])
const ACRONYMS = new Set(["api", "url", "sql", "http", "llm", "mcp", "sdk", "cli", "pdf"])

export function isCacheHitTier(tier: string | null | undefined): boolean {
  return typeof tier === "string" && HIT_TIERS.has(tier)
}

export function formatCacheTierLabel(tier: CacheHitTier | string): string {
  switch (tier) {
    case "exact":
      return "Exact"
    case "semantic":
      return "Semantic"
    case "bm25":
      return "Keyword"
    case "hybrid":
      return "Hybrid"
    case "url":
      return "URL"
    case "bypass":
      return "Bypassed"
    default:
      return "Live"
  }
}

export function formatCacheTierDetail(tier: CacheHitTier | string): string {
  switch (tier) {
    case "exact":
      return "L1 exact query cache"
    case "semantic":
      return "L2 dense semantic embedding cache"
    case "bm25":
      return "BM25 lexical keyword cache"
    case "hybrid":
      return "Hybrid dense + BM25 RRF cache"
    case "url":
      return "L3 canonical URL document cache"
    case "bypass":
      return "Cache bypassed for this request"
    default:
      return "Fetched live from upstream provider"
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
    default:
      return "neutral"
  }
}

function resolveAgeSeconds(
  ageSeconds: number | null | undefined,
  cachedAt?: string | null
): number | null {
  if (typeof ageSeconds === "number" && Number.isFinite(ageSeconds)) return ageSeconds
  if (!cachedAt) return null
  const parsed = Date.parse(cachedAt)
  return Number.isNaN(parsed) ? null : Math.max(0, Math.floor((Date.now() - parsed) / 1000))
}

export function formatCacheAge(
  ageSeconds: number | null | undefined,
  cachedAt?: string | null
): string {
  const seconds = resolveAgeSeconds(ageSeconds, cachedAt)
  if (seconds === null) return "—"
  const safe = Math.max(0, Math.floor(seconds))
  if (safe < 5) return "just now"
  if (safe < 60) return `${safe}s ago`
  if (safe < 3600) return `${Math.floor(safe / 60)}m ago`
  if (safe < 86400) {
    const h = Math.floor(safe / 3600)
    const m = Math.floor((safe % 3600) / 60)
    return m > 0 ? `${h}h ${m}m ago` : `${h}h ago`
  }
  return `${Math.floor(safe / 86400)}d ago`
}

export function formatDurationSeconds(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds <= 0) return "Off"
  if (seconds < 60) return `${Math.round(seconds)}s`
  if (seconds < 3600) return `${Math.round(seconds / 60)}m`
  if (seconds < 86400) return `${Math.round(seconds / 3600)}h`
  return `${Math.round(seconds / 86400)}d`
}

export function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 0) return "0 B"
  if (bytes < 1000) return `${Math.round(bytes)} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  if (bytes < 1024 * 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
  return `${(bytes / (1024 * 1024 * 1024)).toFixed(2)} GB`
}

export function formatUsdSavings(usd: number | null | undefined): string {
  if (usd === undefined || usd === null || !Number.isFinite(usd) || usd <= 0) return "$0.00"
  if (usd < 0.01) return `$${usd.toFixed(4)}`
  return `$${usd.toFixed(2)}`
}

export function formatPercent(ratio: number): string {
  if (!Number.isFinite(ratio)) return "0.0%"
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

/** Keep evergreen/semi-static quiet neutral so cache layers and status dots own color. */
export function categoryTone(category: CacheVolatilityTier | string): TagTone {
  switch (category) {
    case "dynamic":
      return "warning"
    case "realtime":
      return "danger"
    default:
      return "neutral"
  }
}

export function formatSubCategory(raw: string): string {
  const words = raw.split(/[_\s-]+/).filter(Boolean)
  if (words.length === 0) return "General"
  return words
    .map((word, idx) => {
      const lower = word.toLowerCase()
      if (ACRONYMS.has(lower)) return lower.toUpperCase()
      return idx === 0 ? lower.charAt(0).toUpperCase() + lower.slice(1) : lower
    })
    .join(" ")
}

export function formatScopeLabel(scope: string): string {
  if (scope.startsWith("account:")) return "Account shared"
  if (scope.startsWith("project:")) return "Project isolated"
  return scope
}
