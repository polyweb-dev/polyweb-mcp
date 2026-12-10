/**
 * HTTP client and wire decoders for project & system cache endpoints.
 */
import { requestJson } from "@/shared/api/client"
import type {
  CacheBackendKind,
  CacheCategoryStats,
  CacheCleanupResult,
  CacheConnectionTestRequest,
  CacheConnectionTestResult,
  CacheEntriesResponse,
  CacheEntrySummary,
  CacheMetricsSnapshot,
  CacheRetrievalMode,
  CacheSecretSlotsStatus,
  CacheSystemConfigResponse,
  CacheSystemConfigUpdate,
  CacheTestTarget,
  CacheTimeBucket,
  CacheVolatilityTier,
  ClassificationResult,
  ClassifierBackendKind,
  EmbeddingBackendKind,
  HotQueryStat,
  RerankBackendKind,
  RerankProtocolKind,
  SystemCacheConfig,
} from "../model/types"

type Wire = Record<string, unknown>

function num(value: unknown, fallback = 0): number {
  if (typeof value === "number" && Number.isFinite(value)) return value
  if (typeof value === "string" && value.trim() !== "") {
    const parsed = Number(value)
    if (Number.isFinite(parsed)) return parsed
  }
  return fallback
}

function str(value: unknown, fallback = ""): string {
  return typeof value === "string" ? value : fallback
}

function optStr(value: unknown): string | null {
  return typeof value === "string" && value.length > 0 ? value : null
}

function bool(value: unknown, fallback = false): boolean {
  return typeof value === "boolean" ? value : fallback
}

function numRecord(value: unknown): Record<string, number> {
  if (!value || typeof value !== "object" || Array.isArray(value)) return {}
  const out: Record<string, number> = {}
  for (const [k, v] of Object.entries(value as Wire)) {
    out[k] = num(v, 0)
  }
  return out
}

function decodeCategoryStats(raw: unknown): CacheCategoryStats {
  const row = (raw ?? {}) as Wire
  return {
    category: str(row.category, "semi_static") as CacheVolatilityTier,
    entries: num(row.entries),
    pinnedEntries: num(row.pinned_entries),
    payloadBytes: num(row.payload_bytes),
    hits: num(row.hits),
    misses: num(row.misses),
    hitRate: num(row.hit_rate),
    avgTtlSeconds: num(row.avg_ttl_seconds),
  }
}

function decodeTimeBucket(raw: unknown): CacheTimeBucket {
  const row = (raw ?? {}) as Wire
  return {
    bucketStart: str(row.bucket_start),
    exactHits: num(row.exact_hits),
    semanticHits: num(row.semantic_hits),
    bm25Hits: num(row.bm25_hits),
    hybridHits: num(row.hybrid_hits),
    urlHits: num(row.url_hits),
    misses: num(row.misses),
    bypasses: num(row.bypasses),
    estimatedSavingsUsd: num(row.estimated_savings_usd),
  }
}

function decodeHotQuery(raw: unknown): HotQueryStat {
  const row = (raw ?? {}) as Wire
  return {
    queryPreview: str(row.label, str(row.query_preview)),
    operation: str(row.kind, str(row.operation, "search")),
    provider: str(row.provider),
    category: str(row.category, "semi_static") as CacheVolatilityTier,
    hitCount: num(row.hit_count),
    ageSeconds: num(row.age_seconds),
    pinned: bool(row.pinned),
  }
}

export function decodeCacheMetrics(raw: unknown): CacheMetricsSnapshot {
  const d = (raw ?? {}) as Wire
  const speedup = d.speedup_factor
  return {
    windowHours: num(d.window_hours, 24),
    totalLookups: num(d.total_lookups),
    totalHits: num(d.total_hits),
    totalMisses: num(d.total_misses),
    totalBypasses: num(d.total_bypasses),
    hitRate: num(d.hit_rate),
    hitsByTier: numRecord(d.hits_by_tier),
    bypassesByReason: numRecord(d.bypasses_by_reason),
    estimatedSavingsUsd: num(d.estimated_savings_usd),
    quotaCallsAvoided: num(d.quota_calls_avoided),
    avgHitLatencyMs: num(d.avg_hit_latency_ms),
    avgMissLatencyMs: num(d.avg_miss_latency_ms),
    avgPassthroughMs: num(d.avg_passthrough_ms),
    speedupFactor: speedup === null || speedup === undefined ? null : num(speedup),
    storageEntries: num(d.storage_entries),
    storageBytes: num(d.storage_bytes),
    maxCacheBytes: num(d.max_cache_bytes, 536_870_912),
    maxEntries: num(d.max_entries, 50_000),
    headHitShare: num(d.head_hit_share),
    oneHitTailRatio: num(d.one_hit_tail_ratio),
    categories: Array.isArray(d.categories) ? d.categories.map(decodeCategoryStats) : [],
    timeline: Array.isArray(d.timeline) ? d.timeline.map(decodeTimeBucket) : [],
    hotQueries: Array.isArray(d.hot_queries) ? d.hot_queries.map(decodeHotQuery) : [],
    activeBackend: str(d.active_backend, "sqlite") as CacheBackendKind,
    activeRetrievalMode: str(d.active_retrieval_mode, "hybrid") as CacheRetrievalMode,
    embeddingFingerprint: optStr(d.embedding_fingerprint),
    generatedAt: str(d.generated_at),
  }
}

function decodeEntry(raw: unknown): CacheEntrySummary {
  const r = (raw ?? {}) as Wire
  return {
    entryId: str(r.entry_id),
    kind: r.kind === "fetch" ? "fetch" : "search",
    scope: str(r.scope),
    provider: str(r.provider),
    label: str(r.label),
    category: str(r.category, "semi_static") as CacheVolatilityTier,
    subCategory: optStr(r.sub_category),
    pinned: bool(r.pinned),
    hitCount: num(r.hit_count),
    payloadBytes: num(r.payload_bytes),
    createdAt: str(r.created_at),
    expiresAt: str(r.expires_at),
    lastAccessedAt: str(r.last_accessed_at),
    ageSeconds: num(r.age_seconds),
  }
}

function decodeCleanup(raw: unknown): CacheCleanupResult {
  const r = (raw ?? {}) as Wire
  return {
    expiredRemoved: num(r.expired_removed),
    evictedRemoved: num(r.evicted_removed),
    purgedRemoved: num(r.purged_removed),
    vectorRemoved: num(r.vector_removed),
    freedBytes: num(r.freed_bytes),
    remainingEntries: num(r.remaining_entries),
    remainingBytes: num(r.remaining_bytes),
    ranAt: str(r.ran_at),
  }
}

function decodeSystemConfig(raw: unknown): SystemCacheConfig {
  const c = (raw ?? {}) as Wire
  return {
    backend: str(c.backend, "sqlite") as CacheBackendKind,
    qdrantUrl: optStr(c.qdrant_url),
    qdrantGrpcPort: num(c.qdrant_grpc_port, 6334),
    qdrantPreferGrpc: bool(c.qdrant_prefer_grpc, true),
    qdrantCollection: str(c.qdrant_collection, "polyweb_semantic_cache"),
    qdrantCredentialId: optStr(c.qdrant_credential_id),
    retrievalMode: str(c.retrieval_mode, "hybrid") as CacheRetrievalMode,
    embeddingBackend: str(c.embedding_backend, "none") as EmbeddingBackendKind,
    embeddingBaseUrl: optStr(c.embedding_base_url),
    embeddingModel: optStr(c.embedding_model),
    embeddingDimensions: num(c.embedding_dimensions, 512),
    embeddingCredentialId: optStr(c.embedding_credential_id),
    rerankBackend: str(c.rerank_backend, "none") as RerankBackendKind,
    rerankProtocol: str(c.rerank_protocol, "tei") as RerankProtocolKind,
    rerankBaseUrl: optStr(c.rerank_base_url),
    rerankModel: optStr(c.rerank_model),
    rerankCredentialId: optStr(c.rerank_credential_id),
    classifierBackend: str(c.classifier_backend, "heuristic") as ClassifierBackendKind,
    classifierBaseUrl: optStr(c.classifier_base_url),
    classifierModel: optStr(c.classifier_model),
    classifierCredentialId: optStr(c.classifier_credential_id),
    lookupTimeoutMs: num(c.lookup_timeout_ms, 500),
    maxCacheBytes: num(c.max_cache_bytes, 536_870_912),
    maxEntries: num(c.max_entries, 50_000),
    cleanupIntervalSeconds: num(c.cleanup_interval_seconds, 300),
  }
}

function encodeSystemConfig(c: SystemCacheConfig): Wire {
  return {
    backend: c.backend,
    qdrant_url: c.qdrantUrl || null,
    qdrant_grpc_port: c.qdrantGrpcPort,
    qdrant_prefer_grpc: c.qdrantPreferGrpc,
    qdrant_collection: c.qdrantCollection,
    qdrant_credential_id: c.qdrantCredentialId,
    retrieval_mode: c.retrievalMode,
    embedding_backend: c.embeddingBackend,
    embedding_base_url: c.embeddingBaseUrl || null,
    embedding_model: c.embeddingModel || null,
    embedding_dimensions: c.embeddingDimensions,
    embedding_credential_id: c.embeddingCredentialId,
    rerank_backend: c.rerankBackend,
    rerank_protocol: c.rerankProtocol,
    rerank_base_url: c.rerankBaseUrl || null,
    rerank_model: c.rerankModel || null,
    rerank_credential_id: c.rerankCredentialId,
    classifier_backend: c.classifierBackend,
    classifier_base_url: c.classifierBaseUrl || null,
    classifier_model: c.classifierModel || null,
    classifier_credential_id: c.classifierCredentialId,
    lookup_timeout_ms: c.lookupTimeoutMs,
    max_cache_bytes: c.maxCacheBytes,
    max_entries: c.maxEntries,
    cleanup_interval_seconds: c.cleanupIntervalSeconds,
  }
}

export function decodeSystemConfigResponse(raw: unknown): CacheSystemConfigResponse {
  const d = (raw ?? {}) as Wire
  const s = (d.secrets ?? {}) as Wire
  const secrets: CacheSecretSlotsStatus = {
    qdrantConfigured: bool(s.qdrant_configured),
    embeddingConfigured: bool(s.embedding_configured),
    rerankConfigured: bool(s.rerank_configured),
    classifierConfigured: bool(s.classifier_configured),
  }
  return {
    revision: num(d.revision),
    config: decodeSystemConfig(d.config),
    embeddingFingerprint: optStr(d.embedding_fingerprint),
    secrets,
    namespaceResetNotice: bool(d.namespace_reset_notice),
  }
}

export async function getProjectCacheMetrics(
  projectId: string,
  windowHours = 24,
  signal?: AbortSignal
): Promise<CacheMetricsSnapshot> {
  const path = `/api/v1/projects/${encodeURIComponent(projectId)}/cache/metrics?window_hours=${windowHours}`
  const payload = await requestJson<unknown>(path, signal ? { signal } : {})
  return decodeCacheMetrics(payload)
}

export interface CachePurgeOptions {
  category?: CacheVolatilityTier
  tier?: string
  includePinned?: boolean
  expiredOnly?: boolean
}

export async function purgeProjectCache(
  projectId: string,
  options: CachePurgeOptions = {}
): Promise<CacheCleanupResult> {
  const params = new URLSearchParams()
  if (options.category) params.set("category", options.category)
  if (options.tier) params.set("tier", options.tier)
  if (options.includePinned) params.set("include_pinned", "true")
  if (options.expiredOnly) params.set("expired_only", "true")
  const qs = params.toString()
  const base = `/api/v1/projects/${encodeURIComponent(projectId)}/cache`
  const path = qs ? `${base}?${qs}` : base
  const payload = await requestJson<unknown>(path, { method: "DELETE" })
  return decodeCleanup(payload)
}

export async function cleanupProjectCache(projectId: string): Promise<CacheCleanupResult> {
  const path = `/api/v1/projects/${encodeURIComponent(projectId)}/cache/cleanup`
  const payload = await requestJson<unknown>(path, { method: "POST" })
  return decodeCleanup(payload)
}

export async function listProjectCacheEntries(
  projectId: string,
  options: { category?: CacheVolatilityTier; kind?: "search" | "fetch"; pinnedOnly?: boolean; limit?: number } = {},
  signal?: AbortSignal
): Promise<CacheEntriesResponse> {
  const params = new URLSearchParams()
  if (options.category) params.set("category", options.category)
  if (options.kind) params.set("kind", options.kind)
  if (options.pinnedOnly) params.set("pinned_only", "true")
  if (options.limit) params.set("limit", String(options.limit))
  const qs = params.toString()
  const base = `/api/v1/projects/${encodeURIComponent(projectId)}/cache/entries`
  const path = qs ? `${base}?${qs}` : base
  const payload = (await requestJson<unknown>(path, signal ? { signal } : {})) as Wire
  const items = Array.isArray(payload.items) ? payload.items.map(decodeEntry) : []
  return { items, total: num(payload.total, items.length) }
}

export async function pinProjectCacheEntry(
  projectId: string,
  entryId: string,
  pinned: boolean
): Promise<void> {
  const path = `/api/v1/projects/${encodeURIComponent(projectId)}/cache/entries/${encodeURIComponent(entryId)}`
  await requestJson<unknown>(path, {
    method: "PATCH",
    body: JSON.stringify({ pinned }),
  })
}

export async function deleteProjectCacheEntry(projectId: string, entryId: string): Promise<void> {
  const path = `/api/v1/projects/${encodeURIComponent(projectId)}/cache/entries/${encodeURIComponent(entryId)}`
  await requestJson<unknown>(path, { method: "DELETE" })
}

export async function getSystemCacheConfig(
  signal?: AbortSignal
): Promise<CacheSystemConfigResponse> {
  const payload = await requestJson<unknown>(
    "/api/v1/system/cache/config",
    signal ? { signal } : {}
  )
  return decodeSystemConfigResponse(payload)
}

export async function updateSystemCacheConfig(
  update: CacheSystemConfigUpdate
): Promise<CacheSystemConfigResponse> {
  const body: Wire = {
    expected_revision: update.expectedRevision,
    config: encodeSystemConfig(update.config),
    clear_qdrant_api_key: Boolean(update.clearQdrantApiKey),
    clear_embedding_api_key: Boolean(update.clearEmbeddingApiKey),
    clear_rerank_api_key: Boolean(update.clearRerankApiKey),
    clear_classifier_api_key: Boolean(update.clearClassifierApiKey),
  }
  if (update.qdrantApiKey) body.qdrant_api_key = update.qdrantApiKey
  if (update.embeddingApiKey) body.embedding_api_key = update.embeddingApiKey
  if (update.rerankApiKey) body.rerank_api_key = update.rerankApiKey
  if (update.classifierApiKey) body.classifier_api_key = update.classifierApiKey
  const payload = await requestJson<unknown>("/api/v1/system/cache/config", {
    method: "PUT",
    body: JSON.stringify(body),
  })
  return decodeSystemConfigResponse(payload)
}

const TEST_CONN_FIELD_MAP: readonly [keyof CacheConnectionTestRequest, string, boolean][] = [
  ["backend", "backend", false],
  ["qdrantUrl", "qdrant_url", false],
  ["qdrantCollection", "qdrant_collection", false],
  ["qdrantApiKey", "qdrant_api_key", true],
  ["embeddingBackend", "embedding_backend", false],
  ["embeddingBaseUrl", "embedding_base_url", false],
  ["embeddingModel", "embedding_model", false],
  ["embeddingDimensions", "embedding_dimensions", false],
  ["embeddingApiKey", "embedding_api_key", true],
  ["rerankBackend", "rerank_backend", false],
  ["rerankProtocol", "rerank_protocol", false],
  ["rerankBaseUrl", "rerank_base_url", false],
  ["rerankModel", "rerank_model", false],
  ["rerankApiKey", "rerank_api_key", true],
  ["classifierBackend", "classifier_backend", false],
  ["classifierBaseUrl", "classifier_base_url", false],
  ["classifierModel", "classifier_model", false],
  ["classifierApiKey", "classifier_api_key", true],
]

function encodeTestConnectionBody(req: CacheConnectionTestRequest): Wire {
  const body: Wire = { target: req.target }
  for (const [key, wireKey, truthyOnly] of TEST_CONN_FIELD_MAP) {
    const value = req[key]
    if (truthyOnly ? Boolean(value) : value !== undefined) {
      body[wireKey] = value
    }
  }
  return body
}

function optNum(value: unknown): number | null {
  return value === null || value === undefined ? null : num(value)
}

export async function testCacheConnection(
  req: CacheConnectionTestRequest
): Promise<CacheConnectionTestResult> {
  const raw = (await requestJson<unknown>("/api/v1/system/cache/test-connection", {
    method: "POST",
    body: JSON.stringify(encodeTestConnectionBody(req)),
  })) as Wire
  return {
    target: str(raw.target, req.target) as CacheTestTarget,
    ok: bool(raw.ok),
    latencyMs: num(raw.latency_ms),
    detail: str(raw.detail),
    detectedDimensions: optNum(raw.detected_dimensions),
    configuredDimensions: optNum(raw.configured_dimensions),
    dimensionMismatch: bool(raw.dimension_mismatch),
    testedAt: str(raw.tested_at),
  }
}

export async function classifyQuerySystemOne(
  query: string,
  backend?: ClassifierBackendKind
): Promise<ClassificationResult> {
  const body: Wire = { query }
  if (backend) body.backend = backend
  const raw = (await requestJson<unknown>("/api/v1/system/cache/systemone/classify", {
    method: "POST",
    body: JSON.stringify(body),
  })) as Wire
  return {
    category: str(raw.category, "semi_static") as CacheVolatilityTier,
    subCategory: str(raw.sub_category, "general"),
    recommendedTtlSeconds: num(raw.recommended_ttl_seconds),
    staleAfterSeconds: num(raw.stale_after_seconds),
    confidence: num(raw.confidence),
    source: str(raw.source, "systemone_mock") as ClassifierBackendKind,
    reason: str(raw.reason),
    cacheable: bool(raw.cacheable, true),
  }
}
