/** Strict HTTP client and boundary decoders for the system storage API endpoints. */
import { requestJson } from "@/shared/api/client"
import {
  asRecord, decodeOne, decodeShape, optStr, readBool, readEnum, readFlag, readInt, readNonNegNum, readOpt, readString, req, type JsonRecord,
} from "@/shared/api/decode"
import {
  DEPLOYMENT_MODES, OTEL_MODES, OTEL_PROTOCOLS, SQL_ENGINES, SQL_SSL_MODES, STORAGE_PILLARS, TRACE_CAPTURE_MODES, VECTOR_ENGINES, VECTOR_ENGINE_STATUSES,
  type OtelStorageView, type SqlStorageView, type StorageConfigResponse, type StorageConfigUpdate, type StorageProbeDetails,
  type StorageTestRequest, type StorageTestResponse, type VectorEngineOption, type VectorStorageView,
} from "../model/storageTypes"

const CONFIG_PATH = "/api/v1/system/storage/config"
const looseStr = (r: JsonRecord, k: string): string | null => (typeof r[k] === "string" && r[k].trim() ? r[k] : null)
const looseBool = (r: JsonRecord, k: string): boolean | null => (typeof r[k] === "boolean" ? r[k] : null)

const decodeSql = (raw: unknown) => decodeShape<SqlStorageView>(raw, (r) => ({
  engine: req(readEnum(r, "engine", SQL_ENGINES)), deployment_mode: req(readEnum(r, "deployment_mode", DEPLOYMENT_MODES)),
  host: optStr(r, "host"), port: readOpt(r, "port", (x, y) => req(readInt(x, y))), database: req(readString(r, "database")), username: optStr(r, "username"),
  ssl_mode: req(readEnum(r, "ssl_mode", SQL_SSL_MODES)), pool_size: req(readInt(r, "pool_size")), connect_timeout_seconds: req(readInt(r, "connect_timeout_seconds")),
  password_configured: readBool(r, "password_configured"), active_engine: req(readEnum(r, "active_engine", SQL_ENGINES)),
  configured_engine: req(readEnum(r, "configured_engine", SQL_ENGINES)), restart_required: readBool(r, "restart_required"), redacted_dsn: req(readString(r, "redacted_dsn")),
}))

const decodeEngineOption = (raw: unknown) => decodeShape<VectorEngineOption>(raw, (r) => ({
  engine: req(readEnum(r, "engine", VECTOR_ENGINES)), label: req(readString(r, "label")), status: req(readEnum(r, "status", VECTOR_ENGINE_STATUSES)),
  supports_local: readBool(r, "supports_local"), supports_cloud: readBool(r, "supports_cloud"), requires_endpoint: readBool(r, "requires_endpoint"), description: req(readString(r, "description")),
}))
const decodeEngineList = (raw: unknown): VectorEngineOption[] | undefined =>
  Array.isArray(raw) ? raw.map(decodeEngineOption).filter((o): o is VectorEngineOption => o !== null) : undefined

const decodeVector = (raw: unknown) => decodeShape<VectorStorageView>(raw, (r) => ({
  engine: req(readEnum(r, "engine", VECTOR_ENGINES)), deployment_mode: req(readEnum(r, "deployment_mode", DEPLOYMENT_MODES)), endpoint_url: optStr(r, "endpoint_url"),
  collection_name: req(readString(r, "collection_name")), tls_verify: readBool(r, "tls_verify"), timeout_seconds: readNonNegNum(r, "timeout_seconds"),
  embedding_fingerprint: looseStr(r, "embedding_fingerprint"), effective_collection_name: looseStr(r, "effective_collection_name"),
  api_key_configured: readBool(r, "api_key_configured"), available_engines: decodeEngineList(r.available_engines),
}))

const decodeOtel = (raw: unknown) => decodeShape<OtelStorageView>(raw, (r) => ({
  mode: req(readEnum(r, "mode", OTEL_MODES)), deployment_mode: req(readEnum(r, "deployment_mode", DEPLOYMENT_MODES)), endpoint_url: optStr(r, "endpoint_url"),
  protocol: req(readEnum(r, "protocol", OTEL_PROTOCOLS)), sampling_ratio: readNonNegNum(r, "sampling_ratio", 1), default_trace_capture: req(readEnum(r, "default_trace_capture", TRACE_CAPTURE_MODES)),
  retention_days: req(readInt(r, "retention_days")), batch_export_interval_ms: req(readInt(r, "batch_export_interval_ms")),
  api_key_configured: readBool(r, "api_key_configured"), auth_headers_configured: readBool(r, "auth_headers_configured"),
}))

const decodeConfig = (raw: unknown) => decodeShape<StorageConfigResponse>(raw, (r) => ({
  revision: req(readInt(r, "revision")),
  cache_revision: readInt(r, "cache_revision") ?? 0,
  allow_private_endpoints: readFlag(r, "allow_private_endpoints"),
  sql: req(decodeSql(r.sql)),
  vector: req(decodeVector(r.vector)),
  otel: req(decodeOtel(r.otel)),
}))

function decodeDetails(raw: unknown): StorageProbeDetails {
  const r = asRecord(raw) ?? {}
  return {
    reachable: looseBool(r, "reachable"), permissions_ok: looseBool(r, "permissions_ok"), alembic_revision: looseStr(r, "alembic_revision"),
    alembic_head: looseStr(r, "alembic_head"), schema_compatible: looseBool(r, "schema_compatible"), server_version: looseStr(r, "server_version"),
    restart_required: looseBool(r, "restart_required"), effective_collection_name: looseStr(r, "effective_collection_name"), detail: looseStr(r, "detail"),
    mode: looseStr(r, "mode"), protocol: looseStr(r, "protocol"), local_store_ok: looseBool(r, "local_store_ok"),
    otlp_reachable: looseBool(r, "otlp_reachable"), http_status: readInt(r, "http_status"),
  }
}

const decodeTestResponse = (raw: unknown) => decodeShape<StorageTestResponse>(raw, (r) => ({
  ok: readBool(r, "ok"), pillar: req(readEnum(r, "pillar", STORAGE_PILLARS)), latency_ms: readNonNegNum(r, "latency_ms"),
  details: decodeDetails(r.details), error: optStr(r, "error"), tested_at: req(readString(r, "tested_at")),
}))

export const getStorageConfig = async (signal?: AbortSignal): Promise<StorageConfigResponse> =>
  decodeOne(await requestJson<unknown>(CONFIG_PATH, signal ? { signal } : {}), decodeConfig, "storage config")
export const updateStorageConfig = async (update: StorageConfigUpdate): Promise<StorageConfigResponse> =>
  decodeOne(await requestJson<unknown>(CONFIG_PATH, { method: "PUT", body: JSON.stringify(update) }), decodeConfig, "storage config")
export const testStorageConnection = async (payload: StorageTestRequest): Promise<StorageTestResponse> =>
  decodeOne(await requestJson<unknown>("/api/v1/system/storage/test-connection", { method: "POST", body: JSON.stringify(payload) }), decodeTestResponse, "storage connection test")
