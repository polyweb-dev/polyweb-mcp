/**
 * Wire types for the project trace read API
 * (`GET /api/v1/projects/{id}/traces` and its detail).
 *
 * Mirrors the FastAPI contract verbatim (snake_case, ISO-8601 UTC timestamps,
 * numeric milliseconds). Values arriving from the network are still treated as
 * `unknown` by `model/mappers.ts`; these types document the intended shape.
 */

export type BackendTraceOperation = "search" | "fetch"
export type BackendTraceOutcome = "success" | "partial" | "error"
export type BackendTraceSpanKind = "internal" | "server" | "client"

export interface BackendTraceError {
  type: string
  message: string
}

export interface BackendTraceRouting {
  mode: string
  providers?: string[] | null
  fallback?: boolean | null
}

export interface BackendTraceCacheFields {
  cache_hit_tier?: string | null
  cached_at?: string | null
  cache_age_seconds?: number | null
  cache_category?: string | null
}

/** Fast, scannable list row: never carries the query or the results. */
export interface BackendTraceSummary extends BackendTraceCacheFields {
  trace_id: string
  request_id?: string | null
  user_id?: string | null
  actor_type?: "human" | "project_api_key" | null
  actor_id?: string | null
  username?: string | null
  first_name?: string | null
  last_name?: string | null
  /** Only for `project_api_key` actors; `null` once the key no longer exists. */
  api_key_name?: string | null
  api_key_prefix?: string | null
  operation: BackendTraceOperation | null
  started_at: string
  duration_ms: number
  provider: string | null
  outcome: BackendTraceOutcome
  result_count: number | null
  error: BackendTraceError | null
  billed?: boolean | null
  cost_usd?: string | number | null
  native_units?: string | number | null
  unit_kind?: string | null
  cost_estimated?: boolean | null
  retry_count?: number | null
  pending_metering?: boolean | null
  routing?: BackendTraceRouting | null
  provider_options?: Record<string, unknown> | null
  cache_origin?: string | null
  cache_ttl_remaining_seconds?: number | null
  cache_savings_usd?: string | number | null
  cache_saved_cost_usd?: string | number | null
  cache_bypass_reason?: string | null
  cache_similarity?: number | null
  cache_source_provider?: string | null
  cache_mode?: string | null
}

export interface BackendTraceSearchResult {
  title: string
  url: string
  snippet: string
  source: string | null
  score: number | null
  cached?: boolean | null
  cache_tier?: string | null
  cached_at?: string | null
  cache_age_seconds?: number | null
}

export interface BackendTraceSearchOutput extends BackendTraceCacheFields {
  kind: "search_results"
  query: string
  results: BackendTraceSearchResult[]
}

export interface BackendTraceFetchOutput extends BackendTraceCacheFields {
  kind: "fetch_document"
  url: string
  title: string | null
  content: string
  content_length: number
  truncated: boolean
}

/** Tagged union: a future operation adds one member and one tag value. */
export type BackendTraceOutput = BackendTraceSearchOutput | BackendTraceFetchOutput

export interface BackendTraceEvent {
  name: string
  timestamp: string
  attributes: Record<string, unknown>
}

export interface BackendTraceSpan {
  span_id: string
  parent_span_id: string | null
  name: string
  stage: string
  provider: string | null
  kind: BackendTraceSpanKind
  started_at: string
  ended_at: string
  duration_ms: number
  outcome: BackendTraceOutcome
  error: BackendTraceError | null
  events: BackendTraceEvent[]
}

export interface BackendTraceDetail extends BackendTraceSummary {
  input: string | null
  output: BackendTraceOutput | null
  request_options?: Record<string, unknown> | null
  spans: BackendTraceSpan[]
}

export interface BackendTraceList {
  items: BackendTraceSummary[]
  generated_at: string
  /** Opaque, project-bound cursor of the next page; `null` on the last page. */
  next_cursor?: string | null
}
