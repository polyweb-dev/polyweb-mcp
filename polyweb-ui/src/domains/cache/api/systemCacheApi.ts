/** Strict HTTP client and boundary decoders for `/api/v1/system/cache/config`. */
import { requestJson } from "@/shared/api/client"
import { asRecord, decodeOne, readEnum, readFlag, readInt, readString, type JsonRecord } from "@/shared/api/decode"
import {
  CACHE_BACKENDS, CACHE_RETRIEVAL_MODES, CLASSIFIER_BACKENDS, EMBEDDING_BACKENDS, RERANK_BACKENDS,
  type CacheSecretSlotsStatus, type CacheSystemConfigResponse, type CacheSystemConfigUpdate, type SystemCacheConfig,
} from "../model/systemCacheTypes"

const CONFIG_PATH = "/api/v1/system/cache/config"
const INT_KEYS = ["embedding_dimensions", "vault_revision", "lookup_timeout_ms", "max_cache_bytes", "max_entries", "cleanup_interval_seconds"] as const
const OPT_STR_KEYS = ["qdrant_url", "embedding_base_url", "embedding_model", "rerank_base_url", "rerank_model", "classifier_base_url", "classifier_model"] as const

const hasValidEnums = (raw: JsonRecord): boolean =>
  readEnum(raw, "backend", CACHE_BACKENDS) !== null && readEnum(raw, "retrieval_mode", CACHE_RETRIEVAL_MODES) !== null &&
  readEnum(raw, "embedding_backend", EMBEDDING_BACKENDS) !== null && readEnum(raw, "rerank_backend", RERANK_BACKENDS) !== null &&
  readEnum(raw, "classifier_backend", CLASSIFIER_BACKENDS) !== null

const isSystemCacheConfig = (raw: JsonRecord): raw is JsonRecord & SystemCacheConfig =>
  hasValidEnums(raw) && readString(raw, "qdrant_collection") !== null &&
  INT_KEYS.every((k) => readInt(raw, k) !== null) &&
  OPT_STR_KEYS.every((k) => raw[k] === null || raw[k] === undefined || typeof raw[k] === "string")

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
  const revision = readInt(row, "revision")
  const cfg = asRecord(row.config)
  if (revision === null || revision < 0 || cfg === null || !isSystemCacheConfig(cfg)) return null
  return {
    revision, config: { ...cfg }, embedding_fingerprint: readString(row, "embedding_fingerprint")?.trim() || null,
    secrets: decodeSecrets(row.secrets), namespace_reset_notice: readFlag(row, "namespace_reset_notice"),
  }
}

export const getSystemCacheConfig = async (signal?: AbortSignal): Promise<CacheSystemConfigResponse> =>
  decodeOne(await requestJson<unknown>(CONFIG_PATH, signal ? { signal } : {}), decodeConfigResponse, "system cache config")
export const updateSystemCacheConfig = async (update: CacheSystemConfigUpdate): Promise<CacheSystemConfigResponse> =>
  decodeOne(await requestJson<unknown>(CONFIG_PATH, { method: "PUT", body: JSON.stringify(update) }), decodeConfigResponse, "system cache config")
