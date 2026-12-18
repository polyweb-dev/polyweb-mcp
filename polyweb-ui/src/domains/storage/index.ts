/** Public entry of the Storage domain: SQL, vector, and OTel storage administration. */
export { getStorageConfig, testStorageConnection, updateStorageConfig } from "./api/storageApi"
export { OTEL_PROTOCOLS, SQL_SSL_MODES, STORAGE_PILLARS, TRACE_CAPTURE_MODES } from "./model/storageTypes"
export type {
  DeploymentMode, OtelMode, OtelProtocol, OtelStorageUpdate, SqlEngine, SqlSslMode, SqlStorageUpdate, StorageConfigResponse,
  StorageConfigUpdate, StoragePillar, StorageProbeDetails, StorageProbeState, StorageTestRequest, StorageTestResponse,
  TraceCaptureMode, VectorEngine, VectorEngineOption, VectorStorageUpdate,
} from "./model/storageTypes"
