/** Public entry of the Storage domain: SQL storage administration. */
export { getStorageConfig, updateStorageConfig } from "./api/storageApi"
export { STORAGE_PILLARS } from "./model/storageTypes"
export type {
  DeploymentMode, SqlEngine, SqlSslMode, SqlStorageUpdate, StorageConfigResponse, StorageConfigUpdate, StoragePillar,
} from "./model/storageTypes"
