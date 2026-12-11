import type {
  BackendHealth,
  BackendProviderStatus,
} from "@/domains/providers/api/wire"
import type { BackendRoutingConfig } from "@/domains/routing/api/wire"
import {
  CACHE_HIT_TIERS,
  CACHE_VOLATILITY_TIERS,
  type CacheHitTier,
  type CacheVolatilityTier,
  type ItemCacheInfo,
  type ResponseCacheInfo,
} from "@/domains/cache"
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
  ProviderWaterfallItem,
  SearchResponse,
} from "@/domains/execution"
import type { ProviderConfig, ProviderHealthStatus } from "@/domains/providers"
import { normalizeUnitKind } from "@/shared/api/units"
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
    return {
      providerId: itemUiId,
      providerName: providerDisplayName(itemUiId, catalogNameOf),
      latencyMs: item.latency_ms,
      status: item.status,
      resultsCount: item.results_count,
      costCredits: item.cost_credits ?? 0,
      ...(item.error ? { error: item.error } : {}),
    }
  })
}

function matchTier(raw: string | null | undefined): CacheHitTier | undefined {
  return CACHE_HIT_TIERS.find((tier) => tier === raw)
}

function matchVolatility(raw: string | null | undefined): CacheVolatilityTier | undefined {
  return CACHE_VOLATILITY_TIERS.find((tier) => tier === raw)
}

function parseOptionalNumber(raw: number | string | null | undefined): number | undefined {
  if (typeof raw === "number") return Number.isFinite(raw) ? raw : undefined
  if (typeof raw === "string" && raw.trim() !== "") {
    const parsed = Number(raw)
    return Number.isFinite(parsed) ? parsed : undefined
  }
  return undefined
}

function mapItemCache(wire?: BackendItemCacheInfo | null): ItemCacheInfo | undefined {
  if (!wire) return undefined
  const tier = matchTier(wire.tier)
  const category = matchVolatility(wire.category)
  return {
    cached: Boolean(wire.cached),
    ...(tier !== undefined ? { tier } : {}),
    ...(wire.cached_at ? { cachedAt: wire.cached_at } : {}),
    ...(typeof wire.age_seconds === "number" ? { ageSeconds: wire.age_seconds } : {}),
    ...(category !== undefined ? { category } : {}),
    ...(typeof wire.similarity === "number" ? { similarity: wire.similarity } : {}),
    ...(wire.matched_query ? { matchedQuery: wire.matched_query } : {}),
  }
}

function optionalResponseFields(wire: BackendResponseCacheInfo): Partial<ResponseCacheInfo> {
  const category = matchVolatility(wire.category)
  const savings = parseOptionalNumber(wire.estimated_savings_usd)
  const entries: [keyof ResponseCacheInfo, unknown][] = [
    ["cachedAt", wire.cached_at || undefined],
    ["ageSeconds", typeof wire.age_seconds === "number" ? wire.age_seconds : undefined],
    ["ttlSeconds", typeof wire.ttl_seconds === "number" ? wire.ttl_seconds : undefined],
    ["category", category],
    ["similarity", typeof wire.similarity === "number" ? wire.similarity : undefined],
    ["matchedQuery", wire.matched_query || undefined],
    ["estimatedSavingsUsd", savings],
    ["bypassReason", wire.bypass_reason || undefined],
    ["etag", wire.etag || undefined],
    ["modelInferenceMs", typeof wire.model_inference_ms === "number" ? wire.model_inference_ms : undefined],
  ]
  return Object.fromEntries(entries.filter(([, value]) => value !== undefined))
}

function mapResponseCache(wire?: BackendResponseCacheInfo | null): ResponseCacheInfo | undefined {
  if (!wire) return undefined
  return {
    cached: Boolean(wire.cached),
    tier: matchTier(wire.tier) ?? "miss",
    cachedItemCount: typeof wire.cached_item_count === "number" ? wire.cached_item_count : 0,
    liveItemCount: typeof wire.live_item_count === "number" ? wire.live_item_count : 0,
    ...optionalResponseFields(wire),
  }
}

function itemRawSources(
  wireProvider: string,
  result: BackendSearchResponse["results"][number]
): string[] {
  if (Array.isArray(result.metadata?.sources)) return result.metadata.sources as string[]
  return result.sources ?? [wireProvider]
}

function mapSearchResultItem(
  wireProvider: string,
  result: BackendSearchResponse["results"][number],
  index: number
) {
  const rawSources = itemRawSources(wireProvider, result)
  const primarySource = rawSources[0] ?? wireProvider
  const itemProviderId = toUiId(wireProvider === "aggregated" ? primarySource : wireProvider)
  const fallbackName = rawSources.length > 1 ? rawSources.join(", ") : wireProvider
  const cache = mapItemCache(result.cache)
  return {
    id: `${wireProvider}-${index}`,
    providerId: itemProviderId,
    providerName: result.source ?? fallbackName,
    title: result.title,
    url: result.url,
    snippet: result.snippet,
    relevanceScore: result.score ?? 0,
    ...(result.published_at ? { publishedDate: result.published_at.slice(0, 10) } : {}),
    rawMetadata: result.metadata,
    sources: rawSources.map(toUiId),
    ...(cache !== undefined ? { cache } : {}),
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
  const results = wire.results.map((result, index) =>
    mapSearchResultItem(wire.provider, result, index)
  )
  const providerName = providerDisplayName(providerId, options.catalogNameOf)

  const waterfall = mapWaterfall(
    wire.waterfall,
    {
      providerId,
      providerName,
      latencyMs: latency,
      status: "success",
      resultsCount: results.length,
      costCredits: cost,
    },
    options.catalogNameOf
  )

  return {
    query: wire.query,
    results,
    totalResults: wire.total_results ?? results.length,
    selectedProviderId: providerId,
    participatingProviders: wire.participating_providers?.map(toUiId),
    fallbackChain: [providerId],
    waterfall,
    executionTimeMs: latency,
    costEstimateCredits: cost,
    ...usageUnit(wire.usage),
    timestamp: wire.usage?.observed_at ?? new Date().toISOString(),
    traceId: options.traceId ?? null,
    ...(wire.cache ? { cache: mapResponseCache(wire.cache) } : {}),
  }
}

/** Unit kind and display unit of a response's usage event, so the UI can label its cost. */
function usageUnit(usage: BackendSearchResponse["usage"]) {
  return {
    costUnitKind: normalizeUnitKind(usage?.unit_kind ?? null),
    costDisplayUnit: usage?.display_unit ?? null,
  }
}

export function mapFetchResponse(
  wire: BackendFetchResponse,
  options: { wallClockMs: number }
): FetchResponse {
  const providerId = toUiId(wire.provider)
  const executionTimeMs = wire.usage?.latency_ms ?? options.wallClockMs
  const timestamp = wire.usage?.observed_at ?? new Date().toISOString()
  const document = wire.document

  return {
    document: {
      url: document.url,
      title: document.title ?? document.url,
      content: document.content,
      markdown: document.content,
      providerId,
      providerName: wire.provider,
      statusCode: null, // GAP: backend doesn't return status — unavailable
      contentLength: document.content.length,
      executionTimeMs,
    },
    providerId,
    fallbackChain: [providerId],
    costEstimateCredits: parseUnits(wire.usage?.units),
    executionTimeMs,
    timestamp,
    ...(wire.cache ? { cache: mapResponseCache(wire.cache) } : {}),
  }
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
