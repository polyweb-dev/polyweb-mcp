/** Pure drafts, validation, dirty counting, and request builders for System > Storage. */
import type {
  DeploymentMode, SqlEngine, SqlSslMode, SqlStorageUpdate, StorageConfigResponse, StorageConfigUpdate, StoragePillar,
} from "@/domains/storage"

export interface SqlDraft {
  engine: SqlEngine; deployment_mode: DeploymentMode; database: string
  ssl_mode: SqlSslMode; pool_size: string; connect_timeout_seconds: string
}
export interface StorageDraft { sql: SqlDraft }
export type PillarErrors = Partial<Record<string, string>>
export type StorageErrors = Record<StoragePillar, PillarErrors>

const text = (v: string | number | null): string => (v === null ? "" : String(v))

export function draftFromConfig(c: StorageConfigResponse): StorageDraft {
  const { sql } = c
  return {
    sql: {
      engine: sql.engine, deployment_mode: sql.deployment_mode, database: sql.database,
      ssl_mode: sql.ssl_mode, pool_size: text(sql.pool_size), connect_timeout_seconds: text(sql.connect_timeout_seconds),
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

const SQL_POOL_KEYS = ["pool_size", "connect_timeout_seconds"] as const
function activeSqlKeys(d: SqlDraft): ReadonlyArray<keyof SqlDraft> {
  if (d.engine === "sqlite") return ["engine", "deployment_mode", "database", ...SQL_POOL_KEYS]
  return ["engine", "deployment_mode", "database", "ssl_mode", ...SQL_POOL_KEYS]
}

/** SQLite always runs locally. */
const sqlDeployment = (d: SqlDraft): DeploymentMode => (d.engine === "sqlite" ? "local" : d.deployment_mode)

export function validateSql(d: SqlDraft): PillarErrors {
  const errors: PillarErrors = {}
  if (!d.database.trim()) errors.database = d.engine === "sqlite" ? "Enter the database file path" : "Enter the database name"
  rangeRule(errors, "pool_size", d.pool_size, [1, 200])
  rangeRule(errors, "connect_timeout_seconds", d.connect_timeout_seconds, [1, 120])
  return errors
}
export const validateDraft = (d: StorageDraft): StorageErrors => ({ sql: validateSql(d.sql) })

/** Count active fields that differ from the saved draft. */
function countPillarChanges<T extends object>(saved: T, draft: T, keys: ReadonlyArray<keyof T>): number {
  return keys.filter((k) => {
    const a = saved[k], b = draft[k]
    return typeof a === "string" && typeof b === "string" ? a.trim() !== b.trim() : a !== b
  }).length
}
/** Only fields on screen count; a hidden deployment toggle counts as the local deployment the payload sends. */
export const pillarChanges = (saved: StorageDraft, draft: StorageDraft): Record<StoragePillar, number> => ({
  sql: countPillarChanges(saved.sql, { ...draft.sql, deployment_mode: sqlDeployment(draft.sql) }, activeSqlKeys(draft.sql)),
})
/** Engine switch: SQLite keeps a file path without TLS; a server engine starts from an empty database name and `prefer` TLS. */
export function switchSqlEngine(d: SqlDraft, engine: SqlEngine): Partial<SqlDraft> {
  if (engine === "sqlite") return { engine, deployment_mode: "local", database: d.engine === "sqlite" ? d.database : "polyweb.db", ssl_mode: "disable" }
  return d.engine === "sqlite" ? { engine, database: "", ssl_mode: "prefer" } : { engine }
}

/** SQLite sends only its file and pool; server engines include SSL mode. */
export function buildSqlPayload(d: SqlDraft): SqlStorageUpdate {
  const base = { engine: d.engine, deployment_mode: sqlDeployment(d), pool_size: Number(d.pool_size), connect_timeout_seconds: Number(d.connect_timeout_seconds) }
  if (d.engine === "sqlite") return { ...base, database: d.database.trim() }
  return { ...base, database: d.database.trim(), ssl_mode: d.ssl_mode }
}

/** Send only the pillars that changed, so an untouched pillar never rewrites its stored settings. */
export function buildStorageUpdate(revision: number, draft: StorageDraft, changes: Record<StoragePillar, number>): StorageConfigUpdate {
  return { expected_revision: revision, ...(changes.sql > 0 ? { sql: buildSqlPayload(draft.sql) } : {}) }
}
