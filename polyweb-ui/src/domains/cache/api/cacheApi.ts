/**
 * HTTP client and strict wire decoders for project & system cache endpoints.
 * Built on `@/shared/api/decode` with zero unsafe `as` casts.
 */
import { requestJson } from "@/shared/api/client"
import {
  asRecord,
  decodeList,
  decodeOne,
  readEnum,
  readFlag,
  readString,
  type JsonRecord,
} from "@/shared/api/decode"
import {
  CACHE_BACKENDS,
  CACHE_RETRIEVAL_MODES,
  CACHE_TEST_TARGETS,
  CACHE_VOLATILITY_TIERS,
  CLASSIFIER_BACKENDS,
  EMBEDDING_BACKENDS,
  RERANK_BACKENDS,
  type CacheCategoryStats,
  type CacheCleanupResult,
  type CacheConnectionTestRequest,
  type CacheConnectionTestResult,
  type CacheEntriesResponse,
  type CacheEntrySummary,
  type CacheMetricsSnapshot,
  type CacheSystemConfigResponse,
  type CacheSystemConfigUpdate,
  type CacheTimeBucket,
  type CacheVolatilityTier,
  type ClassificationResult,
  type ClassifierBackendKind,
  type HotQueryStat,
  type SystemCacheConfig,
} from "../model/types"

function readNumber(record: JsonRecord, key: string): number | null {
  const value = record[key]
  if (typeof value === "number" && Number.isFinite(value)) return value
  if (typeof value === "string" && value.trim() !== "") {
    const parsed = Number(value)
    if (Number.isFinite(parsed)) return parsed
  }
  return null
}

function numOr(record: JsonRecord, key: string, fallback = 0): number {
  return readNumber(record, key) ?? fallback
}

function optStr(record: JsonRecord, key: string): string | null {
  const value = readString(record, key)
  return value !== null && value.length > 0 ? value : null
}

function readNumRecord(record: JsonRecord, key: string): Record<string, number> {
  const obj = asRecord(record[key])
  if (obj === null) return {}
  const out: Record<string, number> = {}
  for (const [k, v] of Object.entries(obj)) {
    const n = typeof v === "number" && Number.isFinite(v) ? v : Number(v)
    if (Number.isFinite(n)) out[k] = n
  }
  return out
}

function decodeCategoryStats(raw: unknown): CacheCategoryStats | null {
  const row = asRecord(raw)
  if (row === null) return null
  const category = readEnum(row, "category", CACHE_VOLATILITY_TIERS)
  if (category === null) return null
  return {
    category,
    entries: numOr(row, "entries"),
    pinnedEntries: numOr(row, "pinned_entries"),
    payloadBytes: numOr(row, "payload_bytes"),
    hits: numOr(row, "hits"),
    misses: numOr(row, "misses"),
    hitRate: numOr(row, "hit_rate"),
    avgTtlSeconds: numOr(row, "avg_ttl_seconds"),
  }
}

function decodeTimeBucket(raw: unknown): CacheTimeBucket | null {
  const row = asRecord(raw)
  if (row === null) return null
  const bucketStart = readString(row, "bucket_start")
  if (bucketStart === null) return null
  return {
    bucketStart,
    exactHits: numOr(row, "exact_hits"),
    semanticHits: numOr(row, "semantic_hits"),
    bm25Hits: numOr(row, "bm25_hits"),
    hybridHits: numOr(row, "hybrid_hits"),
    urlHits: numOr(row, "url_hits"),
    misses: numOr(row, "misses"),
    bypasses: numOr(row, "bypasses"),
    savingsUsd: numOr(row, "savings_usd"),
  }
}

function decodeHotQuery(raw: unknown): HotQueryStat | null {
  const row = asRecord(raw)
  if (row === null) return null
  const queryPreview = readString(row, "label")
  if (queryPreview === null) return null
  return {
    queryPreview,
    operation: readString(row, "kind") ?? "search",
    provider: readString(row, "provider") ?? "",
    category: readEnum(row, "category", CACHE_VOLATILITY_TIERS) ?? "semi_static",
    hitCount: numOr(row, "hit_count"),
    lastAccessedAt: readString(row, "last_accessed_at") ?? "",
    estimatedSavingsUsd: numOr(row, "estimated_savings_usd"),
    pinned: readFlag(row, "pinned"),
  }
}

function decodeMetricsRecord(raw: unknown): CacheMetricsSnapshot | null {
  const d = asRecord(raw)
  if (d === null) return null
  if (readNumber(d, "total_lookups") === null || readString(d, "generated_at") === null) return null
  return {
    windowHours: numOr(d, "window_hours", 24),
    totalLookups: numOr(d, "total_lookups"),
    totalHits: numOr(d, "total_hits"),
    totalMisses: numOr(d, "total_misses"),
    totalBypasses: numOr(d, "total_bypasses"),
    hitRate: numOr(d, "hit_rate"),
    hitsByTier: readNumRecord(d, "hits_by_tier"),
    bypassesByReason: readNumRecord(d, "bypasses_by_reason"),
    estimatedSavingsUsd: numOr(d, "estimated_savings_usd"),
    quotaCallsAvoided: numOr(d, "quota_calls_avoided"),
    avgHitLatencyMs: numOr(d, "avg_hit_latency_ms"),
    avgMissLatencyMs: numOr(d, "avg_miss_latency_ms"),
    avgPassthroughMs: numOr(d, "avg_passthrough_ms"),
    speedupFactor: readNumber(d, "speedup_factor"),
    storageEntries: numOr(d, "storage_entries"),
    storageBytes: numOr(d, "storage_bytes"),
    maxCacheBytes: numOr(d, "max_cache_bytes", 536_870_912),
    maxEntries: numOr(d, "max_entries", 50_000),
    headHitShare: numOr(d, "head_hit_share"),
    oneHitTailRatio: numOr(d, "one_hit_tail_ratio"),
    categories: Array.isArray(d.categories) ? decodeList(d.categories, decodeCategoryStats, "categories") : [],
    timeline: Array.isArray(d.timeline) ? decodeList(d.timeline, decodeTimeBucket, "timeline") : [],
    hotQueries: Array.isArray(d.hot_queries) ? decodeList(d.hot_queries, decodeHotQuery, "hot queries") : [],
    activeBackend: readEnum(d, "active_backend", CACHE_BACKENDS) ?? "sqlite",
    activeRetrievalMode: readEnum(d, "active_retrieval_mode", CACHE_RETRIEVAL_MODES) ?? "hybrid",
    embeddingFingerprint: optStr(d, "embedding_fingerprint"),
    generatedAt: readString(d, "generated_at") ?? "",
  }
}

export function decodeCacheMetrics(raw: unknown): CacheMetricsSnapshot {
  return decodeOne(raw, decodeMetricsRecord, "cache metrics")
}

function strOr(record: JsonRecord, key: string, fallback = ""): string {
  return readString(record, key) ?? fallback
}

function decodeEntry(raw: unknown): CacheEntrySummary | null {
  const r = asRecord(raw)
  const entryId = r ? readString(r, "entry_id") : null
  if (r === null || entryId === null) return null
  return {
    entryId,
    kind: r.kind === "fetch" ? "fetch" : "search",
    scope: strOr(r, "scope"),
    provider: strOr(r, "provider"),
    label: strOr(r, "label"),
    category: readEnum(r, "category", CACHE_VOLATILITY_TIERS) ?? "semi_static",
    subCategory: optStr(r, "sub_category"),
    pinned: readFlag(r, "pinned"),
    hitCount: numOr(r, "hit_count"),
    payloadBytes: numOr(r, "payload_bytes"),
    createdAt: strOr(r, "created_at"),
    expiresAt: strOr(r, "expires_at"),
    lastAccessedAt: strOr(r, "last_accessed_at"),
    ageSeconds: numOr(r, "age_seconds"),
  }
}

function decodeCleanup(raw: unknown): CacheCleanupResult | null {
  const r = asRecord(raw)
  if (r === null || readString(r, "ran_at") === null) return null
  return {
    expiredRemoved: numOr(r, "expired_removed"),
    evictedRemoved: numOr(r, "evicted_removed"),
    purgedRemoved: numOr(r, "purged_removed"),
    vectorRemoved: numOr(r, "vector_removed"),
    freedBytes: numOr(r, "freed_bytes"),
    remainingEntries: numOr(r, "remaining_entries"),
    remainingBytes: numOr(r, "remaining_bytes"),
    ranAt: readString(r, "ran_at") ?? "",
  }
}

function decodeSystemConfig(raw: unknown): SystemCacheConfig | null {
  const c = asRecord(raw)
  if (c === null) return null
  return {
    backend: readEnum(c, "backend", CACHE_BACKENDS) ?? "sqlite",
    qdrantUrl: optStr(c, "qdrant_url"),
    qdrantCollection: readString(c, "qdrant_collection") ?? "polyweb_semantic_cache",
    retrievalMode: readEnum(c, "retrieval_mode", CACHE_RETRIEVAL_MODES) ?? "hybrid",
    embeddingBackend: readEnum(c, "embedding_backend", EMBEDDING_BACKENDS) ?? "none",
    embeddingBaseUrl: optStr(c, "embedding_base_url"),
    embeddingModel: optStr(c, "embedding_model"),
    embeddingDimensions: numOr(c, "embedding_dimensions", 512),
    rerankBackend: readEnum(c, "rerank_backend", RERANK_BACKENDS) ?? "none",
    rerankBaseUrl: optStr(c, "rerank_base_url"),
    rerankModel: optStr(c, "rerank_model"),
    classifierBackend: readEnum(c, "classifier_backend", CLASSIFIER_BACKENDS) ?? "heuristic",
    classifierBaseUrl: optStr(c, "classifier_base_url"),
    classifierModel: optStr(c, "classifier_model"),
    vaultRevision: numOr(c, "vault_revision", 0),
    lookupTimeoutMs: numOr(c, "lookup_timeout_ms", 500),
    maxCacheBytes: numOr(c, "max_cache_bytes", 536_870_912),
    maxEntries: numOr(c, "max_entries", 50_000),
    cleanupIntervalSeconds: numOr(c, "cleanup_interval_seconds", 300),
  }
}

function encodeSystemConfig(c: SystemCacheConfig): JsonRecord {
  return {
    backend: c.backend,
    qdrant_url: c.qdrantUrl || null,
    qdrant_collection: c.qdrantCollection.trim(),
    retrieval_mode: c.retrievalMode,
    embedding_backend: c.embeddingBackend,
    embedding_base_url: c.embeddingBaseUrl || null,
    embedding_model: c.embeddingModel || null,
    embedding_dimensions: c.embeddingDimensions,
    rerank_backend: c.rerankBackend,
    rerank_base_url: c.rerankBaseUrl || null,
    rerank_model: c.rerankModel || null,
    classifier_backend: c.classifierBackend,
    classifier_base_url: c.classifierBaseUrl || null,
    classifier_model: c.classifierModel || null,
    vault_revision: c.vaultRevision,
    lookup_timeout_ms: c.lookupTimeoutMs,
    max_cache_bytes: c.maxCacheBytes,
    max_entries: c.maxEntries,
    cleanup_interval_seconds: c.cleanupIntervalSeconds,
  }
}

function decodeSystemConfigRecord(raw: unknown): CacheSystemConfigResponse | null {
  const d = asRecord(raw)
  if (d === null) return null
  const revision = readNumber(d, "revision")
  const config = decodeSystemConfig(d.config)
  if (revision === null || config === null) return null
  const s = asRecord(d.secrets) ?? {}
  return {
    revision,
    config,
    embeddingFingerprint: optStr(d, "embedding_fingerprint"),
    secrets: {
      qdrantConfigured: readFlag(s, "qdrant_configured"),
      embeddingConfigured: readFlag(s, "embedding_configured"),
      rerankConfigured: readFlag(s, "rerank_configured"),
      classifierConfigured: readFlag(s, "classifier_configured"),
    },
    namespaceResetNotice: readFlag(d, "namespace_reset_notice"),
  }
}

export function decodeSystemConfigResponse(raw: unknown): CacheSystemConfigResponse {
  return decodeOne(raw, decodeSystemConfigRecord, "system cache config")
}

export async function getProjectCacheMetrics(
  projectId: string,
  windowHours = 24,
  signal?: AbortSignal
): Promise<CacheMetricsSnapshot> {
  const base = `/api/v1/projects/${encodeURIComponent(projectId)}/cache/metrics`
  const payload = await requestJson<unknown>(`${base}?window_hours=${windowHours}`, signal ? { signal } : {})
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
  const payload = await requestJson<unknown>(qs ? `${base}?${qs}` : base, { method: "DELETE" })
  return decodeOne(payload, decodeCleanup, "cache purge result")
}

export async function cleanupProjectCache(projectId: string): Promise<CacheCleanupResult> {
  const path = `/api/v1/projects/${encodeURIComponent(projectId)}/cache/cleanup`
  const payload = await requestJson<unknown>(path, { method: "POST" })
  return decodeOne(payload, decodeCleanup, "cache cleanup result")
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
  const payload = await requestJson<unknown>(qs ? `${base}?${qs}` : base, signal ? { signal } : {})
  const record = asRecord(payload)
  if (record === null || !Array.isArray(record.items)) {
    throw new Error("cache entries response could not be read")
  }
  const items = decodeList(record.items, decodeEntry, "cache entries")
  return { items, total: numOr(record, "total", items.length) }
}

export async function pinProjectCacheEntry(
  projectId: string,
  entryId: string,
  pinned: boolean
): Promise<void> {
  const path = `/api/v1/projects/${encodeURIComponent(projectId)}/cache/entries/${encodeURIComponent(entryId)}`
  await requestJson<unknown>(path, { method: "PATCH", body: JSON.stringify({ pinned }) })
}

export async function deleteProjectCacheEntry(projectId: string, entryId: string): Promise<void> {
  const path = `/api/v1/projects/${encodeURIComponent(projectId)}/cache/entries/${encodeURIComponent(entryId)}`
  await requestJson<unknown>(path, { method: "DELETE" })
}

export async function getSystemCacheConfig(
  signal?: AbortSignal
): Promise<CacheSystemConfigResponse> {
  const payload = await requestJson<unknown>("/api/v1/system/cache/config", signal ? { signal } : {})
  return decodeSystemConfigResponse(payload)
}

export async function updateSystemCacheConfig(
  update: CacheSystemConfigUpdate
): Promise<CacheSystemConfigResponse> {
  const body: JsonRecord = {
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

const PROBE_FIELDS_BY_TARGET: Record<
  CacheConnectionTestRequest["target"],
  readonly [keyof CacheConnectionTestRequest, string, boolean][]
> = {
  vector_store: [
    ["backend", "backend", false],
    ["qdrantUrl", "qdrant_url", false],
    ["qdrantCollection", "qdrant_collection", false],
    ["qdrantApiKey", "qdrant_api_key", true],
  ],
  embedding: [
    ["embeddingBackend", "embedding_backend", false],
    ["embeddingBaseUrl", "embedding_base_url", false],
    ["embeddingModel", "embedding_model", false],
    ["embeddingDimensions", "embedding_dimensions", false],
    ["embeddingApiKey", "embedding_api_key", true],
  ],
  rerank: [
    ["rerankBackend", "rerank_backend", false],
    ["rerankBaseUrl", "rerank_base_url", false],
    ["rerankModel", "rerank_model", false],
    ["rerankApiKey", "rerank_api_key", true],
  ],
  classifier: [
    ["classifierBackend", "classifier_backend", false],
    ["classifierBaseUrl", "classifier_base_url", false],
    ["classifierModel", "classifier_model", false],
    ["classifierApiKey", "classifier_api_key", true],
  ],
}

function encodeTestConnectionBody(req: CacheConnectionTestRequest): JsonRecord {
  const body: JsonRecord = { target: req.target }
  for (const [key, wireKey, nonEmptyOnly] of PROBE_FIELDS_BY_TARGET[req.target]) {
    const rawValue = req[key]
    const value =
      key === "qdrantCollection" && typeof rawValue === "string" ? rawValue.trim() : rawValue
    if (nonEmptyOnly ? Boolean(value) : value !== undefined) {
      body[wireKey] = value
    }
  }
  return body
}

function decodeTestResult(raw: unknown): CacheConnectionTestResult | null {
  const r = asRecord(raw)
  if (r === null) return null
  const target = readEnum(r, "target", CACHE_TEST_TARGETS)
  if (target === null || typeof r.ok !== "boolean") return null
  return {
    target,
    ok: r.ok,
    latencyMs: numOr(r, "latency_ms"),
    detail: readString(r, "detail") ?? "",
    detectedDimensions: readNumber(r, "detected_dimensions"),
    configuredDimensions: readNumber(r, "configured_dimensions"),
    dimensionMismatch: readFlag(r, "dimension_mismatch"),
    testedAt: readString(r, "tested_at") ?? "",
  }
}

export async function testCacheConnection(
  req: CacheConnectionTestRequest,
  signal?: AbortSignal
): Promise<CacheConnectionTestResult> {
  const payload = await requestJson<unknown>("/api/v1/system/cache/test-connection", {
    method: "POST",
    body: JSON.stringify(encodeTestConnectionBody(req)),
    ...(signal ? { signal } : {}),
  })
  return decodeOne(payload, decodeTestResult, "cache connection test result")
}

function decodeClassification(raw: unknown): ClassificationResult | null {
  const r = asRecord(raw)
  if (r === null) return null
  const category = readEnum(r, "category", CACHE_VOLATILITY_TIERS)
  if (category === null) return null
  return {
    category,
    subCategory: readString(r, "sub_category") ?? "general",
    recommendedTtlSeconds: numOr(r, "recommended_ttl_seconds"),
    confidence: numOr(r, "confidence"),
    source: readEnum(r, "source", CLASSIFIER_BACKENDS) ?? "systemone_mock",
    reason: readString(r, "reason") ?? "",
    cacheable: r.cacheable !== false,
  }
}

export async function classifyQuerySystemOne(
  query: string,
  backend?: ClassifierBackendKind,
  signal?: AbortSignal
): Promise<ClassificationResult> {
  const body: JsonRecord = { query }
  if (backend) body.backend = backend
  const payload = await requestJson<unknown>("/api/v1/system/cache/systemone/classify", {
    method: "POST",
    body: JSON.stringify(body),
    ...(signal ? { signal } : {}),
  })
  return decodeOne(payload, decodeClassification, "SystemOne classification")
}
