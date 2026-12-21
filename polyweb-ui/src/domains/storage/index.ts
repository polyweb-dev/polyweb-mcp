/** Public entry of the Storage domain: SQL storage administration and probes. */
export { getStorageConfig, testStorageConnection, updateStorageConfig } from "./api/storageApi"
export { SQL_SSL_MODES, STORAGE_PILLARS } from "./model/storageTypes"
export type {
  DeploymentMode, SqlEngine, SqlSslMode, SqlStorageUpdate, StorageConfigResponse, StorageConfigUpdate, StoragePillar,
  StorageProbeDetails, StorageProbeState, StorageTestRequest, StorageTestResponse,
} from "./model/storageTypes"
