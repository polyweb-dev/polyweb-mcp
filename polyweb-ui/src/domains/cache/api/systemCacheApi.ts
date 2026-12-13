/** Strict HTTP client and boundary decoders for `/api/v1/system/cache/config`. */
import { requestJson } from "@/shared/api/client"
import { asRecord, decodeOne, readEnum, readFlag, readInt, readString, type JsonRecord } from "@/shared/api/decode"
import {
  CACHE_BACKENDS, CACHE_RETRIEVAL_MODES, CACHE_TEST_TARGETS, CACHE_VOLATILITY_TIERS,
  CLASSIFIER_BACKENDS, EMBEDDING_BACKENDS, RERANK_BACKENDS,
  type CacheClassifyRequest, type CacheClassifyResponse, type CacheCleanupResult,
  type CacheConnectionTestRequest, type CacheConnectionTestResponse, type CacheSecretSlotsStatus,
  type CacheSystemConfigResponse, type CacheSystemConfigUpdate, type SystemCacheConfig,
} from "../model/systemCacheTypes"

const CONFIG_PATH = "/api/v1/system/cache/config"
const readBool = (r: JsonRecord, k: string): boolean | null => (typeof r[k] === "boolean" ? r[k] : null)
const readNat = (r: JsonRecord, k: string, min = 0): number | null => { const v = readInt(r, k); return v !== null && v >= min ? v : null }
const readNum = (r: JsonRecord, k: string, max = Number.POSITIVE_INFINITY): number | null => (typeof r[k] === "number" && Number.isFinite(r[k]) && r[k] >= 0 && r[k] <= max ? r[k] : null)
const readOpt = <T>(r: JsonRecord, k: string, fn: (r: JsonRecord, k: string) => T | null): T | null | undefined => (r[k] == null ? null : (fn(r, k) ?? undefined))

function decodeConfigCore(raw: JsonRecord) {
  const backend = readEnum(raw, "backend", CACHE_BACKENDS), retrieval_mode = readEnum(raw, "retrieval_mode", CACHE_RETRIEVAL_MODES)
  const embedding_backend = readEnum(raw, "embedding_backend", EMBEDDING_BACKENDS), rerank_backend = readEnum(raw, "rerank_backend", RERANK_BACKENDS)
  const classifier_backend = readEnum(raw, "classifier_backend", CLASSIFIER_BACKENDS), qdrant_collection = readString(raw, "qdrant_collection")
  const embedding_dimensions = readInt(raw, "embedding_dimensions"), vault_revision = readInt(raw, "vault_revision")
  if (!backend || !retrieval_mode || !embedding_backend || !rerank_backend || !classifier_backend || qdrant_collection === null || embedding_dimensions === null || vault_revision === null) return null
  return { backend, retrieval_mode, embedding_backend, rerank_backend, classifier_backend, qdrant_collection, embedding_dimensions, vault_revision }
}
function decodeConfigLimits(raw: JsonRecord) {
  const lookup_timeout_ms = readInt(raw, "lookup_timeout_ms"), max_cache_bytes = readInt(raw, "max_cache_bytes"), max_entries = readInt(raw, "max_entries"), cleanup_interval_seconds = readInt(raw, "cleanup_interval_seconds")
  if (lookup_timeout_ms === null || max_cache_bytes === null || max_entries === null || cleanup_interval_seconds === null) return null
  return { lookup_timeout_ms, max_cache_bytes, max_entries, cleanup_interval_seconds }
}
function decodeConfigOptStrs(raw: JsonRecord) {
  const qdrant_url = readOpt(raw, "qdrant_url", readString), embedding_base_url = readOpt(raw, "embedding_base_url", readString), embedding_model = readOpt(raw, "embedding_model", readString)
  const rerank_base_url = readOpt(raw, "rerank_base_url", readString), rerank_model = readOpt(raw, "rerank_model", readString), classifier_base_url = readOpt(raw, "classifier_base_url", readString), classifier_model = readOpt(raw, "classifier_model", readString)
  if (qdrant_url === undefined || embedding_base_url === undefined || embedding_model === undefined || rerank_base_url === undefined || rerank_model === undefined || classifier_base_url === undefined || classifier_model === undefined) return null
  return { qdrant_url, embedding_base_url, embedding_model, rerank_base_url, rerank_model, classifier_base_url, classifier_model }
}
const decodeConfig = (raw: JsonRecord): SystemCacheConfig | null => {
  const core = decodeConfigCore(raw), limits = decodeConfigLimits(raw), strs = decodeConfigOptStrs(raw)
  return core && limits && strs ? { ...core, ...limits, ...strs } : null
}

function decodeSecrets(raw: unknown): CacheSecretSlotsStatus {
  const s = asRecord(raw) ?? {}
  return {
    qdrant_configured: readFlag(s, "qdrant_configured"), embedding_configured: readFlag(s, "embedding_configured"),
    rerank_configured: readFlag(s, "rerank_configured"), classifier_configured: readFlag(s, "classifier_configured"),
  }
}

function decodeConfigResponse(payload: unknown): CacheSystemConfigResponse | null {
  const row = asRecord(payload)
  if (row === null) return null
  const revision = readNat(row, "revision"), cfg = asRecord(row.config), config = cfg ? decodeConfig(cfg) : null
  if (revision === null || config === null) return null
  return {
    revision, config, embedding_fingerprint: readString(row, "embedding_fingerprint")?.trim() || null,
    secrets: decodeSecrets(row.secrets), namespace_reset_notice: readFlag(row, "namespace_reset_notice"),
  }
}

function decodeConnectionTest(payload: unknown): CacheConnectionTestResponse | null {
  const row = asRecord(payload)
  if (row === null) return null
  const target = readEnum(row, "target", CACHE_TEST_TARGETS), ok = readBool(row, "ok"), latency_ms = readNum(row, "latency_ms"), detail = readString(row, "detail"), tested_at = readString(row, "tested_at")
  const detected_dimensions = readOpt(row, "detected_dimensions", (r, k) => readNat(r, k, 1)), configured_dimensions = readOpt(row, "configured_dimensions", (r, k) => readNat(r, k, 1))
  if (!target || ok === null || latency_ms === null || detail === null || tested_at === null || detected_dimensions === undefined || configured_dimensions === undefined) return null
  return { target, ok, latency_ms, detail, detected_dimensions, configured_dimensions, dimension_mismatch: readFlag(row, "dimension_mismatch"), tested_at }
}

function decodeClassifyOpt(row: JsonRecord) {
  const sub_category = readOpt(row, "sub_category", readString), inference_ms = readOpt(row, "inference_ms", readNum), model = readOpt(row, "model", readString)
  const cacheable_score = readOpt(row, "cacheable_score", (r, k) => readNum(r, k, 1))
  return sub_category === undefined || inference_ms === undefined || cacheable_score === undefined || model === undefined ? null : { sub_category, inference_ms, cacheable_score, model }
}
function decodeClassifyResponse(payload: unknown): CacheClassifyResponse | null {
  const row = asRecord(payload)
  if (row === null) return null
  const opt = decodeClassifyOpt(row), category = readEnum(row, "category", CACHE_VOLATILITY_TIERS), recommended_ttl_seconds = readNat(row, "recommended_ttl_seconds")
  const confidence = readNum(row, "confidence", 1), source = readEnum(row, "source", CLASSIFIER_BACKENDS), reason = readString(row, "reason"), cacheable = readBool(row, "cacheable")
  if (!opt || !category || recommended_ttl_seconds === null || confidence === null || !source || reason === null || cacheable === null) return null
  return { category, recommended_ttl_seconds, confidence, source, reason, cacheable, ...opt }
}

function decodeCleanupRemovals(row: JsonRecord) {
  const expired_removed = readNat(row, "expired_removed"), evicted_removed = readNat(row, "evicted_removed"), purged_removed = readNat(row, "purged_removed"), vector_removed = readNat(row, "vector_removed")
  return expired_removed === null || evicted_removed === null || purged_removed === null || vector_removed === null ? null : { expired_removed, evicted_removed, purged_removed, vector_removed }
}
function decodeCleanupResult(payload: unknown): CacheCleanupResult | null {
  const row = asRecord(payload)
  if (row === null) return null
  const removals = decodeCleanupRemovals(row), freed_bytes = readNat(row, "freed_bytes"), remaining_entries = readNat(row, "remaining_entries"), remaining_bytes = readNat(row, "remaining_bytes"), ran_at = readString(row, "ran_at")
  if (!removals || freed_bytes === null || remaining_entries === null || remaining_bytes === null || ran_at === null) return null
  return { ...removals, freed_bytes, remaining_entries, remaining_bytes, ran_at }
}

export const getSystemCacheConfig = async (signal?: AbortSignal): Promise<CacheSystemConfigResponse> =>
  decodeOne(await requestJson<unknown>(CONFIG_PATH, signal ? { signal } : {}), decodeConfigResponse, "system cache config")
export const updateSystemCacheConfig = async (update: CacheSystemConfigUpdate): Promise<CacheSystemConfigResponse> =>
  decodeOne(await requestJson<unknown>(CONFIG_PATH, { method: "PUT", body: JSON.stringify(update) }), decodeConfigResponse, "system cache config")
export const testSystemCacheConnection = async (payload: CacheConnectionTestRequest): Promise<CacheConnectionTestResponse> =>
  decodeOne(await requestJson<unknown>("/api/v1/system/cache/test-connection", { method: "POST", body: JSON.stringify(payload) }), decodeConnectionTest, "cache connection test")
export const classifySystemCacheQuery = async (payload: CacheClassifyRequest): Promise<CacheClassifyResponse> =>
  decodeOne(await requestJson<unknown>("/api/v1/system/cache/systemone/classify", { method: "POST", body: JSON.stringify(payload) }), decodeClassifyResponse, "cache query classification")
export const cleanupSystemCache = async (): Promise<CacheCleanupResult> =>
  decodeOne(await requestJson<unknown>("/api/v1/system/cache/cleanup", { method: "POST" }), decodeCleanupResult, "cache cleanup result")
