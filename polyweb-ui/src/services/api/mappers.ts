import type {
  BackendHealth,
  BackendProviderStatus,
} from "@/domains/providers/api/wire"
import type { BackendRoutingConfig } from "@/domains/routing/api/wire"
import type {
  BackendFetchResponse,
  BackendItemCacheInfo,
  BackendResponseCacheInfo,
  BackendSearchResponse,
} from "@/domains/execution/api/wire"
import type {
  BackendDashboard,
  BackendDashboardUsage,
} from "@/domains/dashboard/api/wire"
import type { StaticProviderMeta } from "./providerCatalog"
import type {
  DashboardQuota,
  UsageEvent,
  UsageTotal,
} from "@/domains/dashboard"
import type {
  FetchResponse,
  ProviderPublicMetadata,
  ProviderWaterfallItem,
  SearchResponse,
} from "@/domains/execution"
import type { ProviderConfig, ProviderHealthStatus } from "@/domains/providers"
import { normalizeUnitKind } from "@/shared/api/units"
import { parseCacheHitTier, parseCacheOrigin, parseCacheVolatilityTier, type ItemCacheInfo, type ResponseCacheInfo } from "@/shared/lib/cacheProvenance"
import { decodeProviderAccess, toUiId } from "@/domains/providers"

export { toBackendId, toUiId } from "@/domains/providers"

function parseUnits(units: string | undefined): number {
  const parsed = Number.parseFloat(units ?? "0")
  return Number.isFinite(parsed) ? parsed : 0
}

function decimalString(value: string | number | null): string | null {
  return value === null ? null : String(value)
}

export { normalizeUnitKind, unitLabel } from "@/shared/api/units"

function providerDisplayName(
  providerId: string,
  catalogNameOf: (id: string) => string | undefined
): string {
  if (providerId === "aggregated") return "All Providers"
  return catalogNameOf(providerId) ?? providerId
}

/** The reported provider waterfall, or the single answering provider when none was sent. */
function mapWaterfall(
  waterfall: BackendSearchResponse["waterfall"],
  fallback: ProviderWaterfallItem,
  catalogNameOf: (id: string) => string | undefined
): ProviderWaterfallItem[] {
  if (!waterfall || waterfall.length === 0) return [fallback]
  return waterfall.map((item) => {
    const itemUiId = toUiId(item.provider)
    const costUsd = nonNeg(item.cost_usd ?? item.usage?.cost_usd)
    return {
      providerId: itemUiId,
      providerName: providerDisplayName(itemUiId, catalogNameOf),
      latencyMs: item.latency_ms,
      ...(item.provider_latency_ms !== undefined ? { providerLatencyMs: item.provider_latency_ms } : {}),
      status: item.status,
      resultsCount: item.results_count,
      costCredits: item.cost_credits ?? 0,
      ...(costUsd !== undefined ? { costUsd } : {}),
      ...(item.cost_source !== undefined ? { costSource: item.cost_source } : {}),
      ...(item.error ? { error: item.error } : {}),
    }
  })
}

const SENSITIVE_METADATA_KEY = /(?:api[_-]?key|token|secret|authorization|credit[_-]?count|credits?[_-]?remaining|remaining[_-]?credits?|vendor[_-]?body|diagnostic|raw[_-]?error|headers?)/i

function sanitizePublicRecord(raw: Record<string, unknown> | null | undefined): Record<string, unknown> | undefined {
  if (!raw || typeof raw !== "object") return undefined
  const entries = Object.entries(raw).filter(([key]) => !SENSITIVE_METADATA_KEY.test(key))
  return entries.length > 0 ? Object.fromEntries(entries) : undefined
}

function stringField(record: Record<string, unknown>, ...keys: string[]): string | undefined {
  for (const key of keys) {
    const val = record[key]
    if (typeof val === "string" && val.trim()) return val
  }
  return undefined
}

function mapProviderMetadata(raw: Record<string, unknown> | null | undefined): ProviderPublicMetadata | undefined {
  const safe = sanitizePublicRecord(raw)
  if (!safe) return undefined
  const nextCursor = stringField(safe, "next_cursor", "cursor")
  const hasMore = typeof safe.has_more === "boolean" ? safe.has_more : nextCursor !== undefined
  return compact<ProviderPublicMetadata>({
    nextCursor: nextCursor ?? null,
    routeId: stringField(safe, "route_id") ?? null,
    platform: stringField(safe, "platform") ?? null,
    resource: stringField(safe, "resource") ?? null,
    hasMore,
    raw: safe,
  })
}

function metaRetryCount(meta: Record<string, unknown> | undefined): number | null {
  const raw = meta?.retry_count
  return typeof raw === "number" && Number.isInteger(raw) && raw >= 0 ? raw : null
}

function waterfallRetryCount(waterfall: BackendSearchResponse["waterfall"]): number {
  if (!waterfall || waterfall.length < 2) return 0
  const attemptsByProvider = new Map<string, number>()
  for (const item of waterfall) {
    const key = item.provider.trim().toLowerCase()
    if (!key) continue
    attemptsByProvider.set(key, (attemptsByProvider.get(key) ?? 0) + 1)
  }
  let retries = 0
  for (const count of attemptsByProvider.values()) {
    if (count > 1) retries += count - 1
  }
  return retries
}

function isPendingSettlement(usage: BackendSearchResponse["usage"]): true | undefined {
  return usage?.metadata?.pending_settlement === true ? true : undefined
}

function resolvedRetryCount(
  usage: BackendSearchResponse["usage"],
  waterfall: BackendSearchResponse["waterfall"]
): number | undefined {
  const count = metaRetryCount(usage?.metadata) ?? waterfallRetryCount(waterfall)
  return count > 0 ? count : undefined
}

function usageBillingMeta(
  usage: BackendSearchResponse["usage"],
  waterfall: BackendSearchResponse["waterfall"]
) {
  const retryCount = resolvedRetryCount(usage, waterfall)
  if (!usage) return compact({ costUnitKind: null, costDisplayUnit: null, retryCount })
  return compact({
    costUnitKind: normalizeUnitKind(usage.unit_kind ?? null),
    costDisplayUnit: usage.display_unit ?? null,
    costUsd: nonNeg(usage.cost_usd),
    costSource: usage.cost_source ?? undefined,
    pendingMetering: isPendingSettlement(usage),
    retryCount,
  })
}

const nonNeg = (raw: number | string | null | undefined, max = Infinity): number | undefined => {
  const n = typeof raw === "number" ? raw : typeof raw === "string" && raw.trim() ? Number(raw) : Number.NaN
  return Number.isFinite(n) && n >= 0 && n <= max ? n : undefined
}
const str = (v: string | null | undefined): string | undefined => (typeof v === "string" && v.trim() ? v : undefined)
const compact = <T extends object>(obj: T): T =>
  Object.fromEntries(Object.entries(obj).filter(([, v]) => v !== undefined)) as T

function mapItemCache(wire?: BackendItemCacheInfo | null): ItemCacheInfo | undefined {
  if (!wire) return undefined
  const tier = parseCacheHitTier(wire.tier)
  const origin = parseCacheOrigin(wire.origin) ?? (tier === "upstream" ? "upstream" : undefined)
  return compact<ItemCacheInfo>({
    cached: Boolean(wire.cached), tier, origin, cachedAt: str(wire.cached_at),
    ageSeconds: nonNeg(wire.age_seconds), category: parseCacheVolatilityTier(wire.category),
    similarity: nonNeg(wire.similarity, 1), matchedQuery: str(wire.matched_query),
  })
}

function mapResponseCache(wire?: BackendResponseCacheInfo | null): ResponseCacheInfo | undefined {
  const base = mapItemCache(wire)
  if (!wire || !base) return undefined
  const ttlSeconds = nonNeg(wire.ttl_seconds)
  const ttlRemainingSeconds = ttlSeconds !== undefined && base.ageSeconds !== undefined ? Math.max(0, ttlSeconds - base.ageSeconds) : undefined
  return compact<ResponseCacheInfo>({
    ...base, tier: parseCacheHitTier(wire.tier) ?? (wire.cached ? "exact" : "miss"),
    cachedItemCount: nonNeg(wire.cached_item_count) ?? 0, liveItemCount: nonNeg(wire.live_item_count) ?? 0,
    ttlSeconds, ttlRemainingSeconds, estimatedSavingsUsd: nonNeg(wire.estimated_savings_usd),
    bypassReason: str(wire.bypass_reason),
  })
}

const cacheField = <T extends ItemCacheInfo>(cache?: T): { cache?: T } => (cache ? { cache } : {})

function mapSearchResultItem(
  wire: BackendSearchResponse,
  result: BackendSearchResponse["results"][number],
  index: number
) {
  const rawSources = Array.isArray(result.metadata?.sources)
    ? (result.metadata.sources as string[])
    : (result.sources ?? [wire.provider])
  const primarySource = rawSources[0] ?? wire.provider
  const itemProviderId = toUiId(wire.provider === "aggregated" ? primarySource : wire.provider)
  return {
    id: `${wire.provider}-${index}`,
    providerId: itemProviderId,
    providerName: result.source ?? (rawSources.length > 1 ? rawSources.join(", ") : wire.provider),
    title: result.title,
    url: result.url,
    snippet: result.snippet,
    relevanceScore: result.score ?? 0,
    ...(result.published_at ? { publishedDate: result.published_at.slice(0, 10) } : {}),
    rawMetadata: result.metadata,
    sources: rawSources.map(toUiId),
    ...cacheField(mapItemCache(result.cache)),
  }
}

export function mapSearchResponse(
  wire: BackendSearchResponse,
  options: {
    wallClockMs: number
    catalogNameOf: (id: string) => string | undefined
    traceId?: string | null
  }
): SearchResponse {
  const providerId = toUiId(wire.provider)
  const cost = parseUnits(wire.usage?.units)
  const latency = wire.usage?.latency_ms ?? options.wallClockMs
  const results = wire.results.map((result, index) => mapSearchResultItem(wire, result, index))
  const providerName = providerDisplayName(providerId, options.catalogNameOf)
  const waterfall = mapWaterfall(
    wire.waterfall,
    { providerId, providerName, latencyMs: latency, status: "success", resultsCount: results.length, costCredits: cost },
    options.catalogNameOf
  )
  return compact<SearchResponse>({
    query: wire.query,
    results,
    totalResults: wire.total_results ?? results.length,
    selectedProviderId: providerId,
    participatingProviders: wire.participating_providers?.map(toUiId),
    fallbackChain: [providerId],
    waterfall,
    executionTimeMs: latency,
    costEstimateCredits: cost,
    ...usageBillingMeta(wire.usage, wire.waterfall),
    truncated: wire.truncated === true ? true : undefined,
    providerMetadata: mapProviderMetadata(wire.provider_metadata),
    timestamp: wire.usage?.observed_at ?? new Date().toISOString(),
    traceId: options.traceId ?? null,
    cache: mapResponseCache(wire.cache),
  })
}

function mapOptionalFetchWaterfall(
  wire: BackendFetchResponse,
  ctx: {
    providerId: string
    executionTimeMs: number
    cost: number
    catalogNameOf?: (id: string) => string | undefined
  }
): ProviderWaterfallItem[] | undefined {
  if (!wire.waterfall || wire.waterfall.length === 0) return undefined
  const resolveName = ctx.catalogNameOf ?? (() => undefined)
  const fallback: ProviderWaterfallItem = {
    providerId: ctx.providerId,
    providerName: providerDisplayName(ctx.providerId, resolveName),
    latencyMs: ctx.executionTimeMs,
    status: "success",
    resultsCount: 1,
    costCredits: ctx.cost,
  }
  return mapWaterfall(wire.waterfall, fallback, resolveName)
}

export function mapFetchResponse(
  wire: BackendFetchResponse,
  options: {
    wallClockMs: number
    catalogNameOf?: (id: string) => string | undefined
    traceId?: string | null
  }
): FetchResponse {
  const providerId = toUiId(wire.provider)
  const executionTimeMs = wire.usage?.latency_ms ?? options.wallClockMs
  const document = wire.document
  const cost = parseUnits(wire.usage?.units)
  return compact<FetchResponse>({
    document: compact({
      url: document.url,
      title: document.title ?? document.url,
      content: document.content,
      markdown: document.content,
      providerId,
      providerName: wire.provider,
      statusCode: null, // GAP: backend doesn't return status — unavailable
      contentLength: document.content.length,
      executionTimeMs,
      contentType: document.content_type ?? undefined,
      metadata: sanitizePublicRecord(document.metadata),
    }),
    providerId,
    fallbackChain: [providerId],
    costEstimateCredits: cost,
    ...usageBillingMeta(wire.usage, wire.waterfall),
    waterfall: mapOptionalFetchWaterfall(wire, {
      providerId, executionTimeMs, cost, catalogNameOf: options.catalogNameOf,
    }),
    providerMetadata: mapProviderMetadata(wire.provider_metadata),
    executionTimeMs,
    timestamp: wire.usage?.observed_at ?? new Date().toISOString(),
    traceId: options.traceId,
    cache: mapResponseCache(wire.cache),
  })
}

export function mapBackendHealth(
  health: BackendHealth | null,
  breakerState: "closed" | "open" | "half_open"
): ProviderHealthStatus {
  if (breakerState === "open") return "circuit_broken"
  if (health === "healthy") return "healthy"
  if (health === "degraded" || health === "unknown") return "degraded"
  return "offline"
}

export function mergeProviderStatus(
  catalogEntry: StaticProviderMeta,
  wire: BackendProviderStatus
): ProviderConfig {
  const access = decodeProviderAccess(wire.enable_mask, wire.support_mask)
  return {
    id: catalogEntry.id,
    name: catalogEntry.name,
    description: catalogEntry.description,
    baseUrl: catalogEntry.baseUrl,
    isCustom: false,
    capabilities: [...catalogEntry.capabilities],
    enableMask: access.enableMask,
    supportMask: access.supportMask,
    globalEnabled: access.globalEnabled,
    searchEnabled: access.searchEnabled,
    fetchEnabled: access.fetchEnabled,
    healthStatus:
      wire.circuit_breaker.state === "open"
        ? "circuit_broken"
        : wire.secret_presence === "missing" && !catalogEntry.capabilities.includes("keyless_tier")
          ? "offline"
          : mapBackendHealth(wire.health, wire.circuit_breaker.state),
    circuitBreaker: wire.circuit_breaker.state,
    consecutiveFailures: 0,
    latencyP95Ms: wire.latency_p95_ms,
    hasKey: wire.secret_presence === "configured",
    // GAP: 12 — GET status has presence only; fingerprints arrive after secret writes.
    keyMasked: "—",
    keyVaultStatus: wire.secret_presence,
    authHeaderName: catalogEntry.authHeaderName,
    // Confirmed readback only: any raw value outside dev/prod narrows to null
    // so no inferred or unknown environment ever reaches the UI.
    tavilyKeyEnvironment:
      wire.tavily_key_environment === "dev" || wire.tavily_key_environment === "prod"
        ? wire.tavily_key_environment
        : null,
    quota: {
      used: null,
      limit: null,
      unit: "units",
      confidence: "estimated",
      resetPeriod: wire.reset_schedule ?? "—",
      nextReset: "—",
      remaining: null,
      remainingPercent: null,
      unitKind: null,
      displayUnit: null,
      observedAt: null,
      window: null,
    },
  }
}

export function mapDashboardUsage(
  dashboard: BackendDashboard,
  catalogNameOf: (id: string) => string | undefined
): UsageEvent[] {
  return dashboard.recent_usage.map((usage, index) => {
    const providerId = toUiId(usage.provider)
    const unitKind = normalizeUnitKind(usage.unit_kind ?? null)
    return {
      id: `${usage.observed_at}-${usage.provider}-${index}`,
      timestamp: usage.observed_at,
      operation: usage.operation === "fetch" ? "fetch" : "search",
      queryOrUrl: "",
      providerId,
      providerName: catalogNameOf(providerId) ?? usage.provider,
      latencyMs: usage.latency_ms ?? null,
      costCredits: parseUnits(usage.units),
      status: usage.status === "success" ? "success" : "error",
      routeReason: `Recorded ${usage.operation} via ${usage.provider}`,
      fallbackChain: [providerId],
      unitKind,
      displayUnit: usage.display_unit ?? null,
    }
  })
}

export function mapDashboardTotals(dashboard: BackendDashboard): UsageTotal[] {
  return dashboard.usage_totals.map((total: BackendDashboardUsage) => ({
    provider: toUiId(total.provider),
    operation: total.operation,
    total_units: String(total.total_units),
    unitKind: normalizeUnitKind(total.unit_kind ?? null),
    eventCount: total.event_count ?? 0,
  }))
}

export function mapDashboardQuotas(dashboard: BackendDashboard): DashboardQuota[] {
  return dashboard.latest_quota.map((quota) => ({
    provider: toUiId(quota.provider),
    remaining: decimalString(quota.remaining),
    remainingPercent: decimalString(quota.remaining_percent ?? null),
    limit: decimalString(quota.limit),
    observed_at: quota.observed_at,
    source: quota.source,
    unitKind: normalizeUnitKind(quota.unit_kind ?? null),
    displayUnit: quota.display_unit ?? null,
    resetAt: quota.reset_at ?? null,
    window: quota.window ?? null,
  }))
}

export function mapRoutingConfig(
  wire: BackendRoutingConfig
): { enabled: boolean; maxAttempts: number } {
  return {
    enabled: wire.fallback_policy === "chained",
    maxAttempts: wire.max_attempts,
  }
}
