/** Strict HTTP client and boundary decoders for the system storage API endpoints. */
import { requestJson } from "@/shared/api/client"
import { decodeOne, decodeShape, optStr, readBool, readEnum, readFlag, readInt, readOpt, readString, req } from "@/shared/api/decode"
import {
  DEPLOYMENT_MODES, SQL_ENGINES, SQL_SSL_MODES,
  type SqlStorageView, type StorageConfigResponse, type StorageConfigUpdate,
} from "../model/storageTypes"

const CONFIG_PATH = "/api/v1/system/storage/config"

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

export const getStorageConfig = async (signal?: AbortSignal): Promise<StorageConfigResponse> =>
  decodeOne(await requestJson<unknown>(CONFIG_PATH, signal ? { signal } : {}), decodeConfig, "storage config")
export const updateStorageConfig = async (update: StorageConfigUpdate): Promise<StorageConfigResponse> =>
  decodeOne(await requestJson<unknown>(CONFIG_PATH, { method: "PUT", body: JSON.stringify(update) }), decodeConfig, "storage config")
