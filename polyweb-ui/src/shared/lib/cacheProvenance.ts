/** Pure cache provenance contracts and Carbon Black operator formatters. */

export type CacheMode = "auto" | "live" | "cached"
export type CacheHitTier = "exact" | "semantic" | "bm25" | "hybrid" | "url" | "upstream" | "miss" | "bypass"
export type CacheOrigin = "local" | "upstream"
export type CacheVolatilityTier = "realtime" | "dynamic" | "semi_static" | "evergreen"

export interface ItemCacheInfo {
  cached: boolean
  tier?: CacheHitTier
  origin?: CacheOrigin
  cachedAt?: string
  ageSeconds?: number
  ttlRemainingSeconds?: number
  category?: CacheVolatilityTier
  similarity?: number
  matchedQuery?: string
}

export interface ResponseCacheInfo extends ItemCacheInfo {
  tier: CacheHitTier
  ttlSeconds?: number
  cachedItemCount: number
  liveItemCount: number
  estimatedSavingsUsd?: number
  bypassReason?: string
}

const TIERS: Record<CacheHitTier, readonly [string, string]> = {
  exact: ["Exact match", "Exact query cache hit"], semantic: ["Semantic", "Semantic similarity cache hit"],
  bm25: ["Keyword", "Keyword cache hit"], hybrid: ["Hybrid", "Hybrid cache hit"],
  url: ["URL", "URL document cache hit"],
  upstream: ["Upstream cache", "Served from the provider's upstream freshness cache"],
  miss: ["Live", "Cache miss, fetched live from upstream"],
  bypass: ["Bypass", "Cache bypassed for this request"],
}
const VOLATILITY: Record<CacheVolatilityTier, string> = {
  realtime: "Realtime", dynamic: "Dynamic", semi_static: "Semi-static", evergreen: "Evergreen",
}
const BYPASS_REASONS: Record<string, string> = {
  cache_mode_live: "Bypassed by Live cache mode", "compliance:zdr": "Zero data retention",
  "compliance:hipaa": "HIPAA compliance", ttl_zero: "TTL is set to 0",
  cache_unavailable: "Cache store unavailable", cache_disabled: "Caching is disabled for this project",
  "caller:no_cache": "Caller requested no cache", "caller:max_age_zero": "Caller requested max-age 0",
  stateful_fetch: "Stateful fetch options", realtime_query: "Realtime query",
  cache_bypass: "Cache bypassed for this request", cache_miss: "Not found in cache",
  not_in_cache: "Not found in cache", pii_detected: "Personal data detected",
  sensitive_url: "Sensitive URL",
}
const CACHE_MODES: Record<CacheMode, string> = { auto: "Auto", live: "Live", cached: "Cached" }
const DURATION_UNITS: ReadonlyArray<readonly [number, string]> = [[86400, "d"], [3600, "h"], [60, "m"], [1, "s"]]

const humanize = (raw: string): string => {
  const text = raw.replace(/[:_\s-]+/g, " ").trim()
  return text ? `${text[0]?.toUpperCase() ?? ""}${text.slice(1)}` : ""
}
export const isCacheMode = (value: unknown): value is CacheMode => value === "auto" || value === "live" || value === "cached"
export const formatCacheModeLabel = (mode: CacheMode): string => CACHE_MODES[mode]
export const parseCacheOrigin = (raw: string | null | undefined): CacheOrigin | undefined =>
  raw === "local" || raw === "upstream" ? raw : undefined
export const formatCacheOriginLabel = (origin: CacheOrigin): string =>
  origin === "upstream" ? "Upstream" : "Local"
export const parseCacheHitTier = (raw: string | null | undefined): CacheHitTier | undefined =>
  typeof raw === "string" && Object.hasOwn(TIERS, raw) ? (raw as CacheHitTier) : undefined
export const isCacheHitTier = (tier: string | null | undefined): tier is CacheHitTier => {
  const parsed = parseCacheHitTier(tier)
  return parsed !== undefined && parsed !== "miss" && parsed !== "bypass"
}
export const parseCacheVolatilityTier = (raw: string | null | undefined): CacheVolatilityTier | undefined =>
  typeof raw === "string" && Object.hasOwn(VOLATILITY, raw) ? (raw as CacheVolatilityTier) : undefined
export const formatCacheTierLabel = (tier: CacheHitTier | string, bypassReason?: string): string =>
  tier === "bypass" && bypassReason === "cache_mode_live" ? "Live" : TIERS[parseCacheHitTier(tier) ?? "miss"][0]
export const formatCacheTierDetail = (tier: CacheHitTier | string): string => TIERS[parseCacheHitTier(tier) ?? "miss"][1]
export const formatVolatilityLabel = (category: CacheVolatilityTier | string): string =>
  Object.hasOwn(VOLATILITY, category) ? VOLATILITY[category as CacheVolatilityTier] : (humanize(category) || "—")
export const formatSimilarityPercent = (similarity: number | null | undefined): string | undefined =>
  typeof similarity === "number" && Number.isFinite(similarity) && similarity >= 0 && similarity <= 1 ? `${Math.round(similarity * 100)}%` : undefined

export function formatBypassReason(reason: string | null | undefined): string | undefined {
  const key = typeof reason === "string" ? reason.trim() : ""
  if (!key) return undefined
  if (Object.hasOwn(BYPASS_REASONS, key)) return BYPASS_REASONS[key]
  if (key.startsWith("sensitive:")) return "Sensitive content"
  if (key.startsWith("pii:")) return "Personal data detected"
  return humanize(key) || undefined
}

export function formatPolicyBypassReason(reason: string | null | undefined): string | undefined {
  const key = typeof reason === "string" ? reason.trim() : ""
  return key && key !== "cache_miss" && key !== "not_in_cache" ? formatBypassReason(key) : undefined
}

const missNode = (v: unknown): { bypass_reason?: unknown } | null =>
  typeof v === "object" && v !== null && (v as { code?: unknown }).code === "cache_only_miss" ? (v as { bypass_reason?: unknown }) : null

export function cacheOnlyMissCopy(bypassReason?: string | null): { title: string; body: string } {
  const label = formatPolicyBypassReason(bypassReason)
  return label
    ? { title: "Cache bypassed", body: `${label}. Switch cache mode to Live to fetch upstream` }
    : { title: "Not in cache", body: "Switch cache mode to Auto or Live to fetch upstream" }
}

export function formatCacheOnlyMiss(status: number, raw: unknown): string | null {
  if (status !== 504 || typeof raw !== "object" || raw === null) return null
  const node = missNode(raw) ?? missNode((raw as { detail?: unknown }).detail)
  if (!node) return null
  const { title, body } = cacheOnlyMissCopy(typeof node.bypass_reason === "string" ? node.bypass_reason : undefined)
  return `${title}. ${body}`
}

export function parseCacheOnlyMissMessage(error: string): { title: string; body: string } | null {
  const match = /^(Not in cache|Cache bypassed)\.\s*(.+)$/.exec(error)
  return match?.[1] && match[2] ? { title: match[1], body: match[2] } : null
}

export function formatCacheDuration(seconds: number | null | undefined): string {
  if (typeof seconds !== "number" || !Number.isFinite(seconds) || seconds < 0) return "—"
  if (seconds < 1) return "< 1s"
  const unit = DURATION_UNITS.find(([size]) => seconds >= size) ?? [1, "s"]
  return `${Math.floor(seconds / unit[0])}${unit[1]}`
}

export function formatCacheAge(ageSeconds: number | null | undefined, cachedAt?: string | null): string {
  if (typeof ageSeconds === "number" && Number.isFinite(ageSeconds) && ageSeconds >= 0) return formatCacheDuration(ageSeconds)
  const parsed = cachedAt ? Date.parse(cachedAt) : Number.NaN
  return Number.isNaN(parsed) ? "—" : formatCacheDuration(Math.max(0, Math.floor((Date.now() - parsed) / 1000)))
}

export const formatCacheSavingsUsd = (usd: number | null | undefined): string =>
  typeof usd !== "number" || !Number.isFinite(usd) || usd <= 0 ? "$0.00" : usd < 0.01 ? `$${usd.toFixed(4)}` : `$${usd.toFixed(2)}`
