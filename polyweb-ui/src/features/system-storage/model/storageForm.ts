/** Pure drafts, validation, dirty counting, and request builders for System > Storage. */
import { ENDPOINT_URL_ERROR, isValidEndpointUrl } from "@/domains/cache"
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
const DSN_SCHEMES: Record<SqlEngine, RegExp> = { sqlite: /^sqlite(\+aiosqlite)?:\/\//i, postgresql: /^postgres(ql)?(\+\w+)?:\/\//i, mysql: /^(mysql|mariadb)(\+\w+)?:\/\//i }
/** Draft-only keys: they shape the form but never count as a saved setting on their own. */
const UI_ONLY_KEYS = new Set(["input_mode"])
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
export const usesDsn = (d: SqlDraft): boolean => d.engine !== "sqlite" && d.input_mode === "dsn"

/** An empty URL keeps the saved connection; a pasted one must match the chosen engine's scheme. */
function validateDsn(d: SqlDraft, errors: PillarErrors) {
  const dsn = d.dsn.trim()
  if (!dsn || (!/\s/.test(dsn) && DSN_SCHEMES[d.engine].test(dsn))) return
  errors.dsn = `Paste a single-line ${d.engine === "mysql" ? "mysql:// or mariadb://" : "postgresql://"} URL`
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
  if (engines.find((e) => e.engine === d.engine)?.status === "adapter_ready") errors.engine = "This engine is adapter-ready only and cannot be activated yet"
  urlRule(errors, "endpoint_url", d.endpoint_url, d.engine === "qdrant")
  const col = d.collection_name.trim()
  if (!COLLECTION_RE.test(col) || col.includes("..")) errors.collection_name = "Use 1–128 letters, digits, dots, hyphens, or underscores without '..'"
  rangeRule(errors, "timeout_seconds", d.timeout_seconds, [0.5, 120, false])
  return errors
}
export function validateOtel(d: OtelDraft): PillarErrors {
  const errors: PillarErrors = {}
  urlRule(errors, "endpoint_url", d.endpoint_url, d.mode === "otlp" || d.mode === "dual")
  rangeRule(errors, "sampling_ratio", d.sampling_ratio, [0, 1, false])
  rangeRule(errors, "retention_days", d.retention_days, [1, 365])
  rangeRule(errors, "batch_export_interval_ms", d.batch_export_interval_ms, [100, 60_000])
  return errors
}
export const validateDraft = (d: StorageDraft, engines: readonly VectorEngineOption[]): StorageErrors =>
  ({ sql: validateSql(d.sql), vector: validateVector(d.vector, engines), otel: validateOtel(d.otel) })

/** Count fields that differ from the saved draft; a typed secret or a cleared slot counts as one change each. */
export function countPillarChanges<T extends object>(saved: T, draft: T): number {
  return (Object.keys(saved) as Array<keyof T>).filter((k) => {
    if (UI_ONLY_KEYS.has(String(k))) return false
    const a = saved[k], b = draft[k]
    return typeof a === "string" && typeof b === "string" ? a.trim() !== b.trim() : a !== b
  }).length
}
/** A pasted DSN only counts while the URL input is the active connection method. */
export const pillarChanges = (saved: StorageDraft, draft: StorageDraft): Record<StoragePillar, number> => ({
  sql: countPillarChanges(saved.sql, { ...draft.sql, dsn: usesDsn(draft.sql) ? draft.sql.dsn : "" }),
  vector: countPillarChanges(saved.vector, draft.vector), otel: countPillarChanges(saved.otel, draft.otel),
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

export function buildSqlPayload(d: SqlDraft): SqlStorageUpdate {
  const pool = { pool_size: Number(d.pool_size), connect_timeout_seconds: Number(d.connect_timeout_seconds) }
  const pw = secret("password", "clear_password", d.password, d.clear_password)
  if (usesDsn(d) && d.dsn.trim()) return { engine: d.engine, dsn: d.dsn.trim(), ...pool, ...pw }
  return {
    engine: d.engine, deployment_mode: d.deployment_mode, host: orNull(d.host), port: d.port.trim() ? Number(d.port) : null, database: d.database.trim(),
    username: orNull(d.username), ssl_mode: d.ssl_mode, ...pool, ...pw,
  }
}
export const buildVectorPayload = (d: VectorDraft): VectorStorageUpdate => ({
  engine: d.engine, deployment_mode: d.deployment_mode, endpoint_url: orNull(d.endpoint_url), collection_name: d.collection_name.trim(),
  tls_verify: d.tls_verify, timeout_seconds: Number(d.timeout_seconds), ...secret("api_key", "clear_api_key", d.api_key, d.clear_api_key),
})
export const buildOtelPayload = (d: OtelDraft): OtelStorageUpdate => ({
  mode: d.mode, deployment_mode: d.deployment_mode, endpoint_url: orNull(d.endpoint_url), protocol: d.protocol, sampling_ratio: Number(d.sampling_ratio),
  default_trace_capture: d.default_trace_capture, retention_days: Number(d.retention_days), batch_export_interval_ms: Number(d.batch_export_interval_ms),
  ...secret("api_key", "clear_api_key", d.api_key, d.clear_api_key), ...secret("auth_headers", "clear_auth_headers", d.auth_headers, d.clear_auth_headers),
})

/** Send only the pillars that changed, so an untouched pillar never rewrites its stored settings. */
export function buildStorageUpdate(revision: number, draft: StorageDraft, changes: Record<StoragePillar, number>): StorageConfigUpdate {
  return {
    expected_revision: revision, ...(changes.sql > 0 ? { sql: buildSqlPayload(draft.sql) } : {}),
    ...(changes.vector > 0 ? { vector: buildVectorPayload(draft.vector) } : {}), ...(changes.otel > 0 ? { otel: buildOtelPayload(draft.otel) } : {}),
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
  if (!effective || !effective.startsWith(savedName.trim()) || !COLLECTION_RE.test(draftName.trim())) return null
  return draftName.trim() + effective.slice(savedName.trim().length)
}
