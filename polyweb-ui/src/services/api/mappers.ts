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
  ProviderWaterfallItem,
  SearchIntentRoutingInfo,
  SearchResponse,
} from "@/domains/execution"
import type { ProviderConfig, ProviderHealthStatus } from "@/domains/providers"
import { normalizeUnitKind } from "@/shared/api/units"
import { parseCacheHitTier, parseCacheVolatilityTier, type ItemCacheInfo, type ResponseCacheInfo } from "@/shared/lib/cacheProvenance"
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

const nonNeg = (raw: number | string | null | undefined, max = Infinity): number | undefined => {
  const n = typeof raw === "number" ? raw : typeof raw === "string" && raw.trim() ? Number(raw) : Number.NaN
  return Number.isFinite(n) && n >= 0 && n <= max ? n : undefined
}
const str = (v: string | null | undefined): string | undefined => (typeof v === "string" && v.trim() ? v : undefined)
const compact = <T extends object>(obj: T): T =>
  Object.fromEntries(Object.entries(obj).filter(([, v]) => v !== undefined)) as T

function mapItemCache(wire?: BackendItemCacheInfo | null): ItemCacheInfo | undefined {
  if (!wire) return undefined
  return compact<ItemCacheInfo>({
    cached: Boolean(wire.cached), tier: parseCacheHitTier(wire.tier), cachedAt: str(wire.cached_at),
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

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}

function mapIntentRouting(
  providerMetadata?: Record<string, unknown> | null
): SearchIntentRoutingInfo | undefined {
  if (!isRecord(providerMetadata)) return undefined
  const raw = providerMetadata.intent_routing
  if (!isRecord(raw)) return undefined
  const selectedSearchType =
    typeof raw.selected_search_type === "string" ? str(raw.selected_search_type) : undefined
  if (selectedSearchType === undefined) return undefined
  const confidence = typeof raw.confidence === "number" ? nonNeg(raw.confidence, 1) : undefined
  const model = typeof raw.model === "string" ? str(raw.model) : undefined
  const latencyMs = typeof raw.latency_ms === "number" ? nonNeg(raw.latency_ms) : undefined
  const fallbackReason =
    typeof raw.fallback_reason === "string" ? str(raw.fallback_reason) : undefined
  return compact<SearchIntentRoutingInfo>({
    selectedSearchType,
    confidence,
    model,
    latencyMs,
    fallbackReason,
  })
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
  const results = wire.results.map((result, index) => {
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
  })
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

  const intentRouting = mapIntentRouting(wire.provider_metadata)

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
    ...cacheField(mapResponseCache(wire.cache)),
    ...(intentRouting !== undefined ? { intentRouting } : {}),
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
    ...cacheField(mapResponseCache(wire.cache)),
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
