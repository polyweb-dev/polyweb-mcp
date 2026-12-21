/** Wire contracts of the system storage API: SQL database pillar. */

export const SQL_ENGINES = ["sqlite", "postgresql"] as const
export const SQL_SSL_MODES = ["disable", "prefer", "require", "verify-ca", "verify-full"] as const
export const DEPLOYMENT_MODES = ["local", "cloud"] as const
export const STORAGE_PILLARS = ["sql"] as const

export type SqlEngine = (typeof SQL_ENGINES)[number]
export type SqlSslMode = (typeof SQL_SSL_MODES)[number]
export type DeploymentMode = (typeof DEPLOYMENT_MODES)[number]
export type StoragePillar = (typeof STORAGE_PILLARS)[number]

export interface SqlStorageConfig {
  engine: SqlEngine; deployment_mode: DeploymentMode; host: string | null; port: number | null; database: string
  username: string | null; ssl_mode: SqlSslMode; pool_size: number; connect_timeout_seconds: number
}
export interface SqlStorageView extends SqlStorageConfig {
  password_configured: boolean; active_engine: SqlEngine; configured_engine: SqlEngine; restart_required: boolean; redacted_dsn: string
}
export interface StorageConfigResponse {
  revision: number; cache_revision: number; allow_private_endpoints: boolean; sql: SqlStorageView
}

/** Partial pillar updates: an omitted field keeps its stored value. */
export type SqlStorageUpdate = Partial<SqlStorageConfig>
export interface StoragePillarUpdates { sql?: SqlStorageUpdate }
export type StorageConfigUpdate = StoragePillarUpdates & { expected_revision: number; expected_cache_revision?: number }
