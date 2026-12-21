/** Wire contracts of the system storage API: SQL database and vector store pillars. */

export const SQL_ENGINES = ["sqlite", "postgresql"] as const
export const SQL_SSL_MODES = ["disable", "prefer", "require", "verify-ca", "verify-full"] as const
export const VECTOR_ENGINES = ["sqlite", "qdrant", "pgvector", "pinecone", "weaviate", "milvus"] as const
export const VECTOR_ENGINE_STATUSES = ["supported", "adapter_ready"] as const
export const DEPLOYMENT_MODES = ["local", "cloud"] as const
export const STORAGE_PILLARS = ["sql", "vector"] as const

export type SqlEngine = (typeof SQL_ENGINES)[number]
export type SqlSslMode = (typeof SQL_SSL_MODES)[number]
export type VectorEngine = (typeof VECTOR_ENGINES)[number]
export type DeploymentMode = (typeof DEPLOYMENT_MODES)[number]
export type StoragePillar = (typeof STORAGE_PILLARS)[number]

export interface SqlStorageConfig {
  engine: SqlEngine; deployment_mode: DeploymentMode; host: string | null; port: number | null; database: string
  username: string | null; ssl_mode: SqlSslMode; pool_size: number; connect_timeout_seconds: number
}
export interface SqlStorageView extends SqlStorageConfig {
  password_configured: boolean; active_engine: SqlEngine; configured_engine: SqlEngine; restart_required: boolean; redacted_dsn: string
}
export interface VectorEngineOption {
  engine: VectorEngine; label: string; status: (typeof VECTOR_ENGINE_STATUSES)[number]
  supports_local: boolean; supports_cloud: boolean; requires_endpoint: boolean; description: string
}
export interface VectorStorageConfig {
  engine: VectorEngine; deployment_mode: DeploymentMode; endpoint_url: string | null; collection_name: string; tls_verify: boolean; timeout_seconds: number
}
export interface VectorStorageView extends VectorStorageConfig {
  embedding_fingerprint: string | null; effective_collection_name: string | null; api_key_configured: boolean; available_engines: VectorEngineOption[]
}
export interface StorageConfigResponse {
  revision: number; cache_revision: number; allow_private_endpoints: boolean; sql: SqlStorageView; vector: VectorStorageView
}

/** Partial pillar updates: an omitted field keeps its stored value. Write-only secrets ride alongside and are never read back. */
export type SqlStorageUpdate = Partial<SqlStorageConfig> & { dsn?: string; password?: string; clear_password?: boolean }
export type VectorStorageUpdate = Partial<VectorStorageConfig> & { api_key?: string; clear_api_key?: boolean }
export interface StoragePillarUpdates { sql?: SqlStorageUpdate; vector?: VectorStorageUpdate }
export type StorageConfigUpdate = StoragePillarUpdates & { expected_revision: number; expected_cache_revision?: number }
export type StorageTestRequest = StoragePillarUpdates & { pillar: StoragePillar }

/** Probe readout fields across pillars; a field the pillar does not report stays `null`. */
export interface StorageProbeDetails {
  reachable: boolean | null; permissions_ok: boolean | null; alembic_revision: string | null; alembic_head: string | null
  schema_compatible: boolean | null; server_version: string | null; restart_required: boolean | null
  effective_collection_name: string | null; detail: string | null
}
export interface StorageTestResponse {
  ok: boolean; pillar: StoragePillar; latency_ms: number; details: StorageProbeDetails; error: string | null; tested_at: string
}

/** UI state of one pillar's connection test, discriminated so a stale result cannot mix with a running probe. */
export type StorageProbeState =
  | { status: "testing" }
  | { status: "done"; result: StorageTestResponse }
  | { status: "error"; message: string }
