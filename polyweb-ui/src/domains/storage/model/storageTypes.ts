/** Wire contracts of the system storage API: SQL database, vector store, and OTel export pillars. */

export const SQL_ENGINES = ["sqlite", "postgresql"] as const
export const SQL_SSL_MODES = ["disable", "prefer", "require", "verify-ca", "verify-full"] as const
export const VECTOR_ENGINES = ["sqlite", "qdrant", "pgvector", "pinecone", "weaviate", "milvus"] as const
export const VECTOR_ENGINE_STATUSES = ["supported", "adapter_ready"] as const
export const OTEL_MODES = ["local", "otlp", "dual", "none"] as const
export const OTEL_PROTOCOLS = ["otlp_http", "otlp_grpc"] as const
export const TRACE_CAPTURE_MODES = ["full", "metadata"] as const
export const DEPLOYMENT_MODES = ["local", "cloud"] as const
export const STORAGE_PILLARS = ["sql", "vector", "otel"] as const

export type SqlEngine = (typeof SQL_ENGINES)[number]
export type SqlSslMode = (typeof SQL_SSL_MODES)[number]
export type VectorEngine = (typeof VECTOR_ENGINES)[number]
export type OtelMode = (typeof OTEL_MODES)[number]
export type OtelProtocol = (typeof OTEL_PROTOCOLS)[number]
export type TraceCaptureMode = (typeof TRACE_CAPTURE_MODES)[number]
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
export interface OtelStorageConfig {
  mode: OtelMode; deployment_mode: DeploymentMode; endpoint_url: string | null; protocol: OtelProtocol; sampling_ratio: number
  default_trace_capture: TraceCaptureMode; retention_days: number; batch_export_interval_ms: number
}
export interface OtelStorageView extends OtelStorageConfig { api_key_configured: boolean; auth_headers_configured: boolean }
export interface StorageConfigResponse {
  revision: number; cache_revision: number; allow_private_endpoints: boolean; sql: SqlStorageView; vector: VectorStorageView; otel: OtelStorageView
}

/** Partial pillar updates: an omitted field keeps its stored value. Write-only secrets ride alongside and are never read back. */
export type SqlStorageUpdate = Partial<SqlStorageConfig> & { dsn?: string; password?: string; clear_password?: boolean }
export type VectorStorageUpdate = Partial<VectorStorageConfig> & { api_key?: string; clear_api_key?: boolean }
export type OtelStorageUpdate = Partial<OtelStorageConfig> & { api_key?: string; clear_api_key?: boolean; auth_headers?: string; clear_auth_headers?: boolean }
export interface StoragePillarUpdates { sql?: SqlStorageUpdate; vector?: VectorStorageUpdate; otel?: OtelStorageUpdate }
export type StorageConfigUpdate = StoragePillarUpdates & { expected_revision: number; expected_cache_revision?: number }
export type StorageTestRequest = StoragePillarUpdates & { pillar: StoragePillar }

/** Probe readout fields across pillars; a field the pillar does not report stays `null`. */
export interface StorageProbeDetails {
  reachable: boolean | null; permissions_ok: boolean | null; alembic_revision: string | null; alembic_head: string | null
  schema_compatible: boolean | null; server_version: string | null; restart_required: boolean | null
  effective_collection_name: string | null; detail: string | null; mode: string | null; protocol: string | null
  local_store_ok: boolean | null; otlp_reachable: boolean | null; http_status: number | null
}
export interface StorageTestResponse {
  ok: boolean; pillar: StoragePillar; latency_ms: number; details: StorageProbeDetails; error: string | null; tested_at: string
}
export type StorageProbeState =
  | { status: "testing" }
  | { status: "done"; result: StorageTestResponse }
  | { status: "error"; message: string }
