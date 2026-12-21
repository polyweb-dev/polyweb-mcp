/** Pure drafts, validation, dirty counting, and request builders for System > Storage. */
import { ENDPOINT_URL_ERROR, isValidEndpointUrl } from "@/shared/lib/endpointUrl"
import type {
  DeploymentMode, OtelMode, OtelProtocol, OtelStorageUpdate, SqlEngine, SqlSslMode, SqlStorageUpdate, StorageConfigResponse,
  StorageConfigUpdate, StoragePillar, StorageTestRequest, TraceCaptureMode, VectorEngine, VectorEngineOption, VectorStorageUpdate,
} from "@/domains/storage"

export type SqlInputMode = "fields" | "dsn"
export interface SqlDraft {
  engine: SqlEngine; deployment_mode: DeploymentMode; input_mode: SqlInputMode; dsn: string; host: string; port: string; database: string
  username: string; ssl_mode: SqlSslMode; pool_size: string; connect_timeout_seconds: string; password: string; clear_password: boolean
}
export interface VectorDraft {
  engine: VectorEngine; deployment_mode: DeploymentMode; endpoint_url: string; collection_name: string; tls_verify: boolean
  timeout_seconds: string; api_key: string; clear_api_key: boolean
}
export interface OtelDraft {
  mode: OtelMode; deployment_mode: DeploymentMode; endpoint_url: string; protocol: OtelProtocol; sampling_ratio: string
  default_trace_capture: TraceCaptureMode; retention_days: string; batch_export_interval_ms: string
  api_key: string; clear_api_key: boolean; auth_headers: string; clear_auth_headers: boolean
}
export interface StorageDraft { sql: SqlDraft; vector: VectorDraft; otel: OtelDraft }
export type PillarErrors = Partial<Record<string, string>>
export type StorageErrors = Record<StoragePillar, PillarErrors>

const COLLECTION_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/
const isValidCollection = (name: string): boolean => COLLECTION_RE.test(name) && !name.includes("..")
const DSN_SCHEMES: Record<SqlEngine, RegExp> = { sqlite: /^sqlite(\+aiosqlite)?:\/\//i, postgresql: /^postgres(ql)?(\+\w+)?:\/\//i }
const text = (v: string | number | null): string => (v === null ? "" : String(v))
const orNull = (v: string): string | null => v.trim() || null

export function draftFromConfig(c: StorageConfigResponse): StorageDraft {
  const { sql, vector, otel } = c
  return {
    sql: {
      engine: sql.engine, deployment_mode: sql.deployment_mode, input_mode: "fields", dsn: "", host: text(sql.host), port: text(sql.port),
      database: sql.database, username: text(sql.username), ssl_mode: sql.ssl_mode, pool_size: text(sql.pool_size),
      connect_timeout_seconds: text(sql.connect_timeout_seconds), password: "", clear_password: false,
    },
    vector: {
      engine: vector.engine, deployment_mode: vector.deployment_mode, endpoint_url: text(vector.endpoint_url), collection_name: vector.collection_name,
      tls_verify: vector.tls_verify, timeout_seconds: text(vector.timeout_seconds), api_key: "", clear_api_key: false,
    },
    otel: {
      mode: otel.mode, deployment_mode: otel.deployment_mode, endpoint_url: text(otel.endpoint_url), protocol: otel.protocol,
      sampling_ratio: text(otel.sampling_ratio), default_trace_capture: otel.default_trace_capture, retention_days: text(otel.retention_days),
      batch_export_interval_ms: text(otel.batch_export_interval_ms), api_key: "", clear_api_key: false, auth_headers: "", clear_auth_headers: false,
    },
  }
}

/** Return the parsed number when `raw` is in range (and whole when `integer`), else `null`. */
export function parseBounded(raw: string, min: number, max: number, integer = true): number | null {
  const value = raw.trim() ? Number(raw) : Number.NaN
  return Number.isFinite(value) && value >= min && value <= max && (!integer || Number.isInteger(value)) ? value : null
}
const rangeRule = (errors: PillarErrors, key: string, raw: string, [min, max, integer = true]: readonly [number, number, boolean?]) => {
  if (parseBounded(raw, min, max, integer) === null) errors[key] = `Enter ${integer ? "a whole number" : "a number"} from ${min.toLocaleString("en-US")} to ${max.toLocaleString("en-US")}`
}
const urlRule = (errors: PillarErrors, key: string, raw: string, required: boolean) => {
  if (required && !raw.trim()) errors[key] = "Enter the endpoint URL"
  else if (!isValidEndpointUrl(raw)) errors[key] = ENDPOINT_URL_ERROR
}

/*
 * Active fields: each pillar mounts only the inputs its engine or mode needs. Validation, change counting, and the
 * request builders all read the same predicates below, so a hidden field can never block a save, count as a change,
 * or reach the server. An omitted field keeps its stored value on the server.
 */
export const usesDsn = (d: SqlDraft): boolean => d.engine !== "sqlite" && d.input_mode === "dsn"
/** Only Qdrant mounts the endpoint, collection, key, TLS, and timeout fields. */
export const usesVectorEndpoint = (d: VectorDraft): boolean => d.engine === "qdrant"
/** External OTLP and Local + OTLP mount the collector connection fields. */
export const exportsOtel = (d: OtelDraft): boolean => d.mode === "otlp" || d.mode === "dual"
/** Every mode but Disabled mounts sampling and capture; only Local and Local + OTLP keep local history. */
export const recordsOtel = (d: OtelDraft): boolean => d.mode !== "none"
export const keepsLocalOtel = (d: OtelDraft): boolean => d.mode === "local" || d.mode === "dual"

const SQL_POOL_KEYS = ["pool_size", "connect_timeout_seconds"] as const
function activeSqlKeys(d: SqlDraft): ReadonlyArray<keyof SqlDraft> {
  if (d.engine === "sqlite") return ["engine", "deployment_mode", "database", ...SQL_POOL_KEYS]
  if (usesDsn(d)) return ["engine", "deployment_mode", "dsn", ...SQL_POOL_KEYS]
  return ["engine", "deployment_mode", "host", "port", "database", "username", "ssl_mode", ...SQL_POOL_KEYS, "password", "clear_password"]
}
const VECTOR_BASE_KEYS = ["engine", "deployment_mode"] as const
const activeVectorKeys = (d: VectorDraft): ReadonlyArray<keyof VectorDraft> =>
  usesVectorEndpoint(d) ? [...VECTOR_BASE_KEYS, "endpoint_url", "collection_name", "tls_verify", "timeout_seconds", "api_key", "clear_api_key"] : VECTOR_BASE_KEYS
const OTEL_RECORD_KEYS = ["sampling_ratio", "default_trace_capture"] as const
const OTEL_EXPORT_KEYS = ["endpoint_url", "protocol", "batch_export_interval_ms", "api_key", "clear_api_key", "auth_headers", "clear_auth_headers"] as const
const activeOtelKeys = (d: OtelDraft): ReadonlyArray<keyof OtelDraft> =>
  ["mode", "deployment_mode", ...(recordsOtel(d) ? OTEL_RECORD_KEYS : []), ...(keepsLocalOtel(d) ? (["retention_days"] as const) : []), ...(exportsOtel(d) ? OTEL_EXPORT_KEYS : [])]

/** The deployment toggle lives with the server fields; without them the pillar runs locally. */
const sqlDeployment = (d: SqlDraft): DeploymentMode => (d.engine === "sqlite" ? "local" : d.deployment_mode)
const vectorDeployment = (d: VectorDraft): DeploymentMode => (usesVectorEndpoint(d) ? d.deployment_mode : "local")
const otelDeployment = (d: OtelDraft): DeploymentMode => (exportsOtel(d) ? d.deployment_mode : "local")

/** Connection URL mode always needs a URL; it must match the chosen engine's scheme. */
function validateDsn(d: SqlDraft, errors: PillarErrors) {
  const dsn = d.dsn.trim()
  if (!dsn) errors.dsn = "Enter a connection URL"
  else if (/\s/.test(dsn) || !DSN_SCHEMES[d.engine].test(dsn)) errors.dsn = "Paste a single-line postgresql:// URL"
}
function validateSqlConnection(d: SqlDraft, errors: PillarErrors) {
  if (usesDsn(d)) return validateDsn(d, errors)
  if (!d.database.trim()) errors.database = d.engine === "sqlite" ? "Enter the database file path" : "Enter the database name"
  if (d.engine === "sqlite") return
  if (!d.host.trim()) errors.host = "Enter the database host"
  if (d.port.trim()) rangeRule(errors, "port", d.port, [1, 65_535])
}
export function validateSql(d: SqlDraft): PillarErrors {
  const errors: PillarErrors = {}
  validateSqlConnection(d, errors)
  rangeRule(errors, "pool_size", d.pool_size, [1, 200])
  rangeRule(errors, "connect_timeout_seconds", d.connect_timeout_seconds, [1, 120])
  return errors
}
export function validateVector(d: VectorDraft, engines: readonly VectorEngineOption[]): PillarErrors {
  const errors: PillarErrors = {}
  if (engines.find((e) => e.engine === d.engine)?.status === "adapter_ready") errors.engine = "This vector engine is coming soon and cannot be activated yet"
  if (!usesVectorEndpoint(d)) return errors
  urlRule(errors, "endpoint_url", d.endpoint_url, true)
  if (!isValidCollection(d.collection_name.trim())) errors.collection_name = "Use 1–128 letters, digits, dots, hyphens, or underscores without '..'"
  rangeRule(errors, "timeout_seconds", d.timeout_seconds, [0.5, 120, false])
  return errors
}
export function validateOtel(d: OtelDraft): PillarErrors {
  const errors: PillarErrors = {}
  if (recordsOtel(d)) rangeRule(errors, "sampling_ratio", d.sampling_ratio, [0, 1, false])
  if (keepsLocalOtel(d)) rangeRule(errors, "retention_days", d.retention_days, [1, 365])
  if (exportsOtel(d)) {
    urlRule(errors, "endpoint_url", d.endpoint_url, true)
    rangeRule(errors, "batch_export_interval_ms", d.batch_export_interval_ms, [100, 60_000])
  }
  return errors
}
export const validateDraft = (d: StorageDraft, engines: readonly VectorEngineOption[]): StorageErrors =>
  ({ sql: validateSql(d.sql), vector: validateVector(d.vector, engines), otel: validateOtel(d.otel) })

/** Count active fields that differ from the saved draft; a typed secret or a cleared slot counts as one change each. */
function countPillarChanges<T extends object>(saved: T, draft: T, keys: ReadonlyArray<keyof T>): number {
  return keys.filter((k) => {
    const a = saved[k], b = draft[k]
    return typeof a === "string" && typeof b === "string" ? a.trim() !== b.trim() : a !== b
  }).length
}
/** Only fields on screen count; a hidden deployment toggle counts as the local deployment the payload sends. */
export const pillarChanges = (saved: StorageDraft, draft: StorageDraft): Record<StoragePillar, number> => ({
  sql: countPillarChanges(saved.sql, { ...draft.sql, deployment_mode: sqlDeployment(draft.sql) }, activeSqlKeys(draft.sql)),
  vector: countPillarChanges(saved.vector, { ...draft.vector, deployment_mode: vectorDeployment(draft.vector) }, activeVectorKeys(draft.vector)),
  otel: countPillarChanges(saved.otel, { ...draft.otel, deployment_mode: otelDeployment(draft.otel) }, activeOtelKeys(draft.otel)),
})
/** Engine switch: SQLite keeps a file path without TLS; a server engine starts from an empty database name and `prefer` TLS. */
export function switchSqlEngine(d: SqlDraft, engine: SqlEngine): Partial<SqlDraft> {
  if (engine === "sqlite") return { engine, deployment_mode: "local", database: d.engine === "sqlite" ? d.database : "polyweb.db", ssl_mode: "disable" }
  return d.engine === "sqlite" ? { engine, database: "", ssl_mode: "prefer" } : { engine }
}

type SecretPatch<K extends string, C extends string> = Partial<Record<K, string> & Record<C, boolean>>
/** Write-only slot: clearing wins, a typed value rotates, an empty field keeps the stored secret. */
function secret<K extends string, C extends string>(key: K, clearKey: C, value: string, clear: boolean): SecretPatch<K, C> {
  if (clear) return { [clearKey]: true } as SecretPatch<K, C>
  return (value.trim() ? { [key]: value.trim() } : {}) as SecretPatch<K, C>
}

/** SQLite sends only its file and pool; a URL carries the whole server connection (password included); fields send the rest. */
export function buildSqlPayload(d: SqlDraft): SqlStorageUpdate {
  const base = { engine: d.engine, deployment_mode: sqlDeployment(d), pool_size: Number(d.pool_size), connect_timeout_seconds: Number(d.connect_timeout_seconds) }
  if (d.engine === "sqlite") return { ...base, database: d.database.trim() }
  if (usesDsn(d)) return { ...base, dsn: d.dsn.trim() }
  return {
    ...base, host: orNull(d.host), port: d.port.trim() ? Number(d.port) : null, database: d.database.trim(), username: orNull(d.username), ssl_mode: d.ssl_mode,
    ...secret("password", "clear_password", d.password, d.clear_password),
  }
}
export function buildVectorPayload(d: VectorDraft): VectorStorageUpdate {
  const base = { engine: d.engine, deployment_mode: vectorDeployment(d) }
  if (!usesVectorEndpoint(d)) return base
  return {
    ...base, endpoint_url: orNull(d.endpoint_url), collection_name: d.collection_name.trim(), tls_verify: d.tls_verify, timeout_seconds: Number(d.timeout_seconds),
    ...secret("api_key", "clear_api_key", d.api_key, d.clear_api_key),
  }
}
const otelRecording = (d: OtelDraft): OtelStorageUpdate =>
  recordsOtel(d) ? { sampling_ratio: Number(d.sampling_ratio), default_trace_capture: d.default_trace_capture, ...(keepsLocalOtel(d) ? { retention_days: Number(d.retention_days) } : {}) } : {}
const otelExport = (d: OtelDraft): OtelStorageUpdate => (exportsOtel(d) ? {
  endpoint_url: orNull(d.endpoint_url), protocol: d.protocol, batch_export_interval_ms: Number(d.batch_export_interval_ms),
  ...secret("api_key", "clear_api_key", d.api_key, d.clear_api_key), ...secret("auth_headers", "clear_auth_headers", d.auth_headers, d.clear_auth_headers),
} : {})
/** Credentials and the collector endpoint ride only with an exporting mode; the server rejects credentials without an endpoint. */
export const buildOtelPayload = (d: OtelDraft): OtelStorageUpdate => ({ mode: d.mode, deployment_mode: otelDeployment(d), ...otelRecording(d), ...otelExport(d) })

/** Send only the pillars that changed, so an untouched pillar never rewrites its stored settings. */
export function buildStorageUpdate(revision: number, draft: StorageDraft, changes: Record<StoragePillar, number>, cacheRevision = 0): StorageConfigUpdate {
  return {
    expected_revision: revision,
    ...(changes.sql > 0 ? { sql: buildSqlPayload(draft.sql) } : {}),
    ...(changes.vector > 0 ? { expected_cache_revision: cacheRevision, vector: buildVectorPayload(draft.vector) } : {}),
    ...(changes.otel > 0 ? { otel: buildOtelPayload(draft.otel) } : {}),
  }
}
const PROBE_BUILDERS: Record<StoragePillar, (d: StorageDraft) => StorageTestRequest> = {
  sql: (d) => ({ pillar: "sql", sql: buildSqlPayload(d.sql) }),
  vector: (d) => ({ pillar: "vector", vector: buildVectorPayload(d.vector) }),
  otel: (d) => ({ pillar: "otel", otel: buildOtelPayload(d.otel) }),
}
export const buildProbeRequest = (pillar: StoragePillar, draft: StorageDraft): StorageTestRequest => PROBE_BUILDERS[pillar](draft)

/** Live preview of the fingerprint-suffixed collection: the saved suffix carried over to the draft base name. */
export function previewCollection(savedName: string, draftName: string, effective: string | null): string | null {
  if (!effective || !effective.startsWith(savedName.trim()) || !isValidCollection(draftName.trim())) return null
  return draftName.trim() + effective.slice(savedName.trim().length)
}
