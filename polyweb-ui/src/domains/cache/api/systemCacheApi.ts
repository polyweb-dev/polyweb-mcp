/** Strict HTTP client and boundary decoders for `/api/v1/system/cache/config`. */
import { requestJson } from "@/shared/api/client"
import { asRecord, decodeOne, readEnum, readFlag, readInt, readString, type JsonRecord } from "@/shared/api/decode"
import {
  CACHE_BACKENDS, CACHE_RETRIEVAL_MODES, CACHE_TEST_TARGETS, CACHE_VOLATILITY_TIERS, CLASSIFIER_BACKENDS, EMBEDDING_BACKENDS, RERANK_BACKENDS,
  type CacheClassifyRequest, type CacheClassifyResponse, type CacheCleanupResult, type CacheConnectionTestRequest, type CacheConnectionTestResponse, type CacheSecretSlotsStatus, type CacheSystemConfigResponse, type CacheSystemConfigUpdate, type SystemCacheConfig,
} from "../model/systemCacheTypes"

const CONFIG_PATH = "/api/v1/system/cache/config"
const req = <T>(v: T | null): T | undefined => (v === null ? undefined : v)
const readBool = (r: JsonRecord, k: string): boolean | undefined => (typeof r[k] === "boolean" ? r[k] : undefined)
const readNat = (r: JsonRecord, k: string, min = 0): number | undefined => { const v = readInt(r, k); return v !== null && v >= min ? v : undefined }
const readNum = (r: JsonRecord, k: string, max = Number.POSITIVE_INFINITY): number | undefined => (typeof r[k] === "number" && Number.isFinite(r[k]) && r[k] >= 0 && r[k] <= max ? r[k] : undefined)
const readOpt = <T>(r: JsonRecord, k: string, fn: (r: JsonRecord, k: string) => T | undefined): T | null | undefined => (r[k] == null ? null : fn(r, k))
const optStr = (r: JsonRecord, k: string): string | null | undefined => readOpt(r, k, (x, y) => req(readString(x, y)))

function decodeShape<T extends object>(raw: unknown, build: (r: JsonRecord) => { [K in keyof T]: T[K] | undefined }): T | null {
  const row = asRecord(raw), out = row ? build(row) : null
  return out && !Object.values(out).includes(undefined) ? (out as T) : null
}

const decodeConfig = (raw: unknown): SystemCacheConfig | null => decodeShape<SystemCacheConfig>(raw, (r) => ({
  backend: req(readEnum(r, "backend", CACHE_BACKENDS)), retrieval_mode: req(readEnum(r, "retrieval_mode", CACHE_RETRIEVAL_MODES)), embedding_backend: req(readEnum(r, "embedding_backend", EMBEDDING_BACKENDS)),
  rerank_backend: req(readEnum(r, "rerank_backend", RERANK_BACKENDS)), classifier_backend: req(readEnum(r, "classifier_backend", CLASSIFIER_BACKENDS)), qdrant_collection: req(readString(r, "qdrant_collection")),
  embedding_dimensions: req(readInt(r, "embedding_dimensions")), vault_revision: req(readInt(r, "vault_revision")), lookup_timeout_ms: req(readInt(r, "lookup_timeout_ms")),
  max_cache_bytes: req(readInt(r, "max_cache_bytes")), max_entries: req(readInt(r, "max_entries")), cleanup_interval_seconds: req(readInt(r, "cleanup_interval_seconds")),
  qdrant_url: optStr(r, "qdrant_url"), embedding_base_url: optStr(r, "embedding_base_url"), embedding_model: optStr(r, "embedding_model"),
  rerank_base_url: optStr(r, "rerank_base_url"), rerank_model: optStr(r, "rerank_model"), classifier_base_url: optStr(r, "classifier_base_url"), classifier_model: optStr(r, "classifier_model"),
}))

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
  const revision = readNat(row, "revision") ?? null, config = decodeConfig(row.config)
  if (revision === null || config === null) return null
  return {
    revision, config, embedding_fingerprint: readString(row, "embedding_fingerprint")?.trim() || null,
    effective_qdrant_collection: readString(row, "effective_qdrant_collection")?.trim() || null,
    secrets: decodeSecrets(row.secrets), namespace_reset_notice: readFlag(row, "namespace_reset_notice"),
  }
}

const decodeConnectionTest = (payload: unknown): CacheConnectionTestResponse | null => decodeShape<CacheConnectionTestResponse>(payload, (r) => ({
  target: req(readEnum(r, "target", CACHE_TEST_TARGETS)), ok: readBool(r, "ok"), latency_ms: readNum(r, "latency_ms"), detail: req(readString(r, "detail")),
  detected_dimensions: readOpt(r, "detected_dimensions", (x, y) => readNat(x, y, 1)), configured_dimensions: readOpt(r, "configured_dimensions", (x, y) => readNat(x, y, 1)),
  dimension_mismatch: readFlag(r, "dimension_mismatch"), tested_at: req(readString(r, "tested_at")),
}))

const decodeClassifyResponse = (payload: unknown): CacheClassifyResponse | null => decodeShape<CacheClassifyResponse>(payload, (r) => ({
  category: req(readEnum(r, "category", CACHE_VOLATILITY_TIERS)), sub_category: optStr(r, "sub_category"), recommended_ttl_seconds: readNat(r, "recommended_ttl_seconds"),
  confidence: readNum(r, "confidence", 1), source: req(readEnum(r, "source", CLASSIFIER_BACKENDS)), reason: req(readString(r, "reason")), cacheable: readBool(r, "cacheable"),
  inference_ms: readOpt(r, "inference_ms", readNum), cacheable_score: readOpt(r, "cacheable_score", (x, y) => readNum(x, y, 1)), model: optStr(r, "model"),
}))

const decodeCleanupResult = (payload: unknown): CacheCleanupResult | null => decodeShape<CacheCleanupResult>(payload, (r) => ({
  expired_removed: readNat(r, "expired_removed"), evicted_removed: readNat(r, "evicted_removed"), purged_removed: readNat(r, "purged_removed"), vector_removed: readNat(r, "vector_removed"),
  freed_bytes: readNat(r, "freed_bytes"), remaining_entries: readNat(r, "remaining_entries"), remaining_bytes: readNat(r, "remaining_bytes"), ran_at: req(readString(r, "ran_at")),
}))

const postSystemCache = async <T>(path: string, decode: (raw: unknown) => T | null, label: string, body?: unknown): Promise<T> =>
  decodeOne(await requestJson<unknown>(path, body === undefined ? { method: "POST" } : { method: "POST", body: JSON.stringify(body) }), decode, label)

export const getSystemCacheConfig = async (signal?: AbortSignal): Promise<CacheSystemConfigResponse> =>
  decodeOne(await requestJson<unknown>(CONFIG_PATH, signal ? { signal } : {}), decodeConfigResponse, "system cache config")
export const updateSystemCacheConfig = async (update: CacheSystemConfigUpdate): Promise<CacheSystemConfigResponse> =>
  decodeOne(await requestJson<unknown>(CONFIG_PATH, { method: "PUT", body: JSON.stringify(update) }), decodeConfigResponse, "system cache config")
export const testSystemCacheConnection = (payload: CacheConnectionTestRequest) => postSystemCache("/api/v1/system/cache/test-connection", decodeConnectionTest, "cache connection test", payload)
export const classifySystemCacheQuery = (payload: CacheClassifyRequest) => postSystemCache("/api/v1/system/cache/systemone/classify", decodeClassifyResponse, "cache query classification", payload)
export const cleanupSystemCache = () => postSystemCache("/api/v1/system/cache/cleanup", decodeCleanupResult, "cache cleanup result")
