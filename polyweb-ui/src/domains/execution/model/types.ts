import type { UnitKind } from "@/shared/api/units";
import type { CacheMode, ItemCacheInfo, ResponseCacheInfo } from "@/shared/lib/cacheProvenance";
import type {
  BackendFetchProviderOptions,
  BackendSearchProviderOptions,
} from "../api/wire";

export type ExecutionRoutingMode = "auto" | "prefer" | "require" | "fanout";

export interface SearchRequest {
  query: string;
  providerIds?: string[];
  routingMode?: ExecutionRoutingMode;
  allowFallback?: boolean;
  maxResults: number;
  timeoutMs: number;
  fanout?: boolean;
  language?: string | null;
  countryCode?: string | null;
  providerOptions?: BackendSearchProviderOptions;
  cacheMode?: CacheMode;
}

export interface SearchResult {
  id: string;
  providerId: string;
  providerName: string;
  title: string;
  url: string;
  snippet: string;
  relevanceScore: number;
  publishedDate?: string;
  rawMetadata?: Record<string, unknown>;
  sources?: string[];
  cache?: ItemCacheInfo;
}

export interface ProviderWaterfallItem {
  providerId: string;
  providerName: string;
  latencyMs: number;
  providerLatencyMs?: number | null;
  status: "success" | "failed" | "rate_limited" | "skipped";
  resultsCount: number;
  costCredits: number;
  costUsd?: number | null;
  costSource?: "reported" | "estimated" | null;
  error?: string;
}

/** Public, secret-safe continuation and route metadata returned by a provider. */
export interface ProviderPublicMetadata {
  nextCursor?: string | null;
  routeId?: string | null;
  platform?: string | null;
  resource?: string | null;
  hasMore?: boolean;
  raw?: Record<string, unknown>;
}

export interface SearchResponse {
  query: string;
  results: SearchResult[];
  totalResults: number;
  selectedProviderId: string;
  fallbackChain: string[];
  waterfall: ProviderWaterfallItem[];
  executionTimeMs: number;
  costEstimateCredits: number;
  /** Unit kind of `costEstimateCredits`; absent when the response did not say. */
  costUnitKind?: UnitKind | null;
  /** Backend display unit of `costEstimateCredits`, e.g. `requests`. */
  costDisplayUnit?: string | null;
  /** Recorded or catalog-estimated USD cost for the call, when known. */
  costUsd?: number | null;
  costSource?: "reported" | "estimated" | null;
  /** True when metering/credit charge is still pending settlement confirmation. */
  pendingMetering?: boolean;
  /** Count of upstream retry / failover attempts before the final outcome. */
  retryCount?: number;
  /** True when the response was truncated for output budget limits. */
  truncated?: boolean;
  /** Safe public provider metadata (cursor, platform, resource, route id). */
  providerMetadata?: ProviderPublicMetadata | null;
  timestamp: string;
  participatingProviders?: string[];
  /**
   * Trace of this call in the project (`X-Trace-Id`); null when the backend
   * sent none. Absent on results persisted before the field existed.
   */
  traceId?: string | null;
  cache?: ResponseCacheInfo;
}

export interface FetchRequest {
  url: string;
  providerId?: string;
  routingMode?: Exclude<ExecutionRoutingMode, "fanout">;
  allowFallback?: boolean;
  maxChars?: number | null;
  format: "markdown" | "text" | "html";
  includeRawHtml?: boolean;
  timeoutMs: number;
  providerOptions?: BackendFetchProviderOptions;
  cacheMode?: CacheMode;
}

export interface FetchedDocument {
  url: string;
  title: string;
  content: string;
  markdown: string;
  providerId: string;
  providerName: string;
  statusCode: number | null;
  contentLength: number;
  executionTimeMs: number;
  contentType?: string | null;
  metadata?: Record<string, unknown>;
}

export interface FetchResponse {
  document: FetchedDocument;
  providerId: string;
  fallbackChain: string[];
  costEstimateCredits: number;
  costUnitKind?: UnitKind | null;
  costDisplayUnit?: string | null;
  costUsd?: number | null;
  costSource?: "reported" | "estimated" | null;
  pendingMetering?: boolean;
  retryCount?: number;
  waterfall?: ProviderWaterfallItem[];
  providerMetadata?: ProviderPublicMetadata | null;
  executionTimeMs: number;
  timestamp: string;
  traceId?: string | null;
  cache?: ResponseCacheInfo;
}
