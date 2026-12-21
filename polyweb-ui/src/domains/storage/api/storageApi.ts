/** Strict HTTP client and boundary decoders for the system storage API endpoints. */
import { requestJson } from "@/shared/api/client"
import {
  asRecord, decodeOne, decodeShape, optStr, readBool, readEnum, readFlag, readInt, readNonNegNum, readOpt, readString, req, type JsonRecord,
} from "@/shared/api/decode"
import {
  DEPLOYMENT_MODES, SQL_ENGINES, SQL_SSL_MODES, STORAGE_PILLARS,
  type SqlStorageView, type StorageConfigResponse, type StorageConfigUpdate, type StorageProbeDetails, type StorageTestRequest, type StorageTestResponse,
} from "../model/storageTypes"

const CONFIG_PATH = "/api/v1/system/storage/config"
const looseStr = (r: JsonRecord, k: string): string | null => { const v = readString(r, k)?.trim(); return v ? v : null }
const looseBool = (r: JsonRecord, k: string): boolean | null => (typeof r[k] === "boolean" ? r[k] : null)

const decodeSql = (raw: unknown) => decodeShape<SqlStorageView>(raw, (r) => ({
  engine: req(readEnum(r, "engine", SQL_ENGINES)), deployment_mode: req(readEnum(r, "deployment_mode", DEPLOYMENT_MODES)),
  host: optStr(r, "host"), port: readOpt(r, "port", (x, y) => req(readInt(x, y))), database: req(readString(r, "database")), username: optStr(r, "username"),
  ssl_mode: req(readEnum(r, "ssl_mode", SQL_SSL_MODES)), pool_size: req(readInt(r, "pool_size")), connect_timeout_seconds: req(readInt(r, "connect_timeout_seconds")),
  password_configured: readBool(r, "password_configured"), active_engine: req(readEnum(r, "active_engine", SQL_ENGINES)),
  configured_engine: req(readEnum(r, "configured_engine", SQL_ENGINES)), restart_required: readBool(r, "restart_required"), redacted_dsn: req(readString(r, "redacted_dsn")),
}))

const decodeConfig = (raw: unknown) => decodeShape<StorageConfigResponse>(raw, (r) => ({
  revision: req(readInt(r, "revision")),
  cache_revision: readInt(r, "cache_revision") ?? 0,
  allow_private_endpoints: readFlag(r, "allow_private_endpoints"),
  sql: req(decodeSql(r.sql)),
}))

function decodeDetails(raw: unknown): StorageProbeDetails {
  const r = asRecord(raw) ?? {}
  return {
    reachable: looseBool(r, "reachable"), permissions_ok: looseBool(r, "permissions_ok"), alembic_revision: looseStr(r, "alembic_revision"),
    alembic_head: looseStr(r, "alembic_head"), schema_compatible: looseBool(r, "schema_compatible"), server_version: looseStr(r, "server_version"),
    restart_required: looseBool(r, "restart_required"), detail: looseStr(r, "detail"),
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
