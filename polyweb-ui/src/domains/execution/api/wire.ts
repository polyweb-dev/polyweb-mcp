import type { UnitKind } from "@/shared/api/units"
import type { CacheMode } from "@/shared/lib/cacheProvenance"
// Acyclic type-only edge: execution -> routing (routing never imports execution).
import type { BackendRoutingPreference } from "@/domains/routing/api/wire"

export type BackendUsageStatus = "success" | "failure"

/** Provider names are validated by the backend's operation-specific schemas. */
export interface BackendSearchProviderOptions {
  brave?: Record<string, unknown> | null
  exa?: Record<string, unknown> | null
  firecrawl?: Record<string, unknown> | null
  keenable?: Record<string, unknown> | null
  parallel?: Record<string, unknown> | null
  scrapecreators?: Record<string, unknown> | null
  serper?: Record<string, unknown> | null
  tavily?: Record<string, unknown> | null
  tinyfish?: Record<string, unknown> | null
  you?: Record<string, unknown> | null
}

export interface BackendFetchProviderOptions {
  exa?: Record<string, unknown> | null
  firecrawl?: Record<string, unknown> | null
  keenable?: Record<string, unknown> | null
  parallel?: Record<string, unknown> | null
  scrapecreators?: Record<string, unknown> | null
  serper?: Record<string, unknown> | null
  tavily?: Record<string, unknown> | null
  tinyfish?: Record<string, unknown> | null
  you?: Record<string, unknown> | null
}

export interface BackendSearchRequest {
  /** Project of the call; the human session must be an active member. */
  project_id: string
  query: string
  limit: number
  mode?: "turbo" | "fast" | "basic" | "advanced" | null
  extra_bundles?: number
  language: string | null
  country_code: string | null
  domains: string[]
  routing: BackendRoutingPreference
  providerOptions?: BackendSearchProviderOptions | null
  fanout?: boolean
  cache_mode?: CacheMode
}

export interface BackendItemCacheInfo {
  cached: boolean
  tier?: string | null
  origin?: "local" | "upstream" | null
  cached_at?: string | null
  age_seconds?: number | null
  category?: string | null
  similarity?: number | null
  matched_query?: string | null
}

export interface BackendResponseCacheInfo extends BackendItemCacheInfo {
  tier: string
  ttl_seconds?: number | null
  cached_item_count?: number
  live_item_count?: number
  estimated_savings_usd?: string | number | null
  bypass_reason?: string | null
}

export interface BackendSearchResult {
  title: string
  url: string
  snippet: string
  published_at: string | null
  source: string | null
  score: number | null
  metadata: Record<string, unknown>
  sources?: string[]
  cache?: BackendItemCacheInfo | null
}

export interface BackendUsageEvent {
  provider: string
  operation: string
  units: string
  unit_kind?: UnitKind | null
  display_unit?: string | null
  cost_usd?: string | null
  cost_source?: "reported" | "estimated" | null
  observed_at: string
  request_id: string | null
  metadata: Record<string, unknown>
  latency_ms: number | null
  status: BackendUsageStatus
}

export interface BackendProviderTraceItem {
  provider: string
  latency_ms: number
  provider_latency_ms?: number | null
  status: "success" | "failed" | "rate_limited" | "skipped"
  results_count: number
  cost_credits?: number | null
  usage?: BackendUsageEvent | null
  cost_usd?: string | null
  cost_source?: "reported" | "estimated" | null
  error?: string | null
}

export interface BackendSearchResponse {
  query: string
  results: BackendSearchResult[]
  provider: string
  total_results: number | null
  usage: BackendUsageEvent | null
  participating_providers?: string[]
  waterfall?: BackendProviderTraceItem[]
  provider_metadata?: Record<string, unknown> | null
  truncated?: boolean
  cache?: BackendResponseCacheInfo | null
}

export interface BackendFetchRequest {
  /** Project of the call; the human session must be an active member. */
  project_id: string
  url: string
  max_chars: number | null
  routing: BackendRoutingPreference
  providerOptions?: BackendFetchProviderOptions | null
  cache_mode?: CacheMode
}

export interface BackendFetchedDocument {
  url: string
  content: string
  title: string | null
  content_type: string | null
  fetched_at: string
  metadata: Record<string, unknown>
}

export interface BackendFetchResponse {
  provider: string
  document: BackendFetchedDocument
  usage: BackendUsageEvent | null
  waterfall?: BackendProviderTraceItem[]
  provider_metadata?: Record<string, unknown> | null
  cache?: BackendResponseCacheInfo | null
}
