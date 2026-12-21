/** Public entry of the Storage domain: SQL and vector storage administration. */
export { getStorageConfig, testStorageConnection, updateStorageConfig } from "./api/storageApi"
export { SQL_SSL_MODES, STORAGE_PILLARS } from "./model/storageTypes"
export type {
  DeploymentMode, SqlEngine, SqlSslMode, SqlStorageUpdate, StorageConfigResponse, StorageConfigUpdate, StoragePillar,
  StorageProbeDetails, StorageProbeState, StorageTestRequest, StorageTestResponse, VectorEngine, VectorEngineOption, VectorStorageUpdate,
} from "./model/storageTypes"
