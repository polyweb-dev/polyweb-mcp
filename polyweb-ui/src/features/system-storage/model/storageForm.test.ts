import { describe, expect, it } from "vitest"
import type { StorageConfigResponse } from "@/domains/storage"
import {
  buildProbeRequest, buildSqlPayload, buildStorageUpdate, draftFromConfig, pillarChanges,
  switchSqlEngine, validateSql, type StorageDraft,
} from "./storageForm"

const CONFIG: StorageConfigResponse = {
  revision: 4,
  sql: {
    engine: "postgresql", deployment_mode: "cloud", host: "db.neon.tech", port: 5432, database: "polyweb", username: "app", ssl_mode: "require", pool_size: 10,
    connect_timeout_seconds: 10, password_configured: true, active_engine: "postgresql", configured_engine: "postgresql", restart_required: false,
    redacted_dsn: "postgresql://app:***@db.neon.tech:5432/polyweb?sslmode=require",
  },
}

const saved = (): StorageDraft => draftFromConfig(CONFIG)
const withDraft = (patch: (d: StorageDraft) => StorageDraft): StorageDraft => patch(saved())

describe("SQL pillar: SQLite drops server fields", () => {
  const switched = withDraft((d) => {
    const typed = { ...d.sql, port: "99999", password: "typed-secret", username: "stale" }
    return { ...d, sql: { ...typed, ...switchSqlEngine(typed, "sqlite") } }
  })

  it("ignores an invalid leftover port and typed password", () => {
    expect(validateSql(switched.sql)).toEqual({})
  })

  it("sends only the engine, local deployment, database file, and pool", () => {
    expect(buildSqlPayload(switched.sql)).toEqual({ engine: "sqlite", deployment_mode: "local", database: "polyweb.db", pool_size: 10, connect_timeout_seconds: 10 })
    expect(buildProbeRequest("sql", switched)).toEqual({ pillar: "sql", sql: { engine: "sqlite", deployment_mode: "local", database: "polyweb.db", pool_size: 10, connect_timeout_seconds: 10 } })
  })

  it("does not count the hidden password as a change", () => {
    expect(pillarChanges(saved(), switched).sql).toBe(3)
  })
})

describe("SQL pillar: connection URL mode", () => {
  const sqliteSaved = draftFromConfig({
    ...CONFIG, sql: { ...CONFIG.sql, engine: "sqlite", deployment_mode: "local", host: null, port: null, database: "polyweb.db", username: null, ssl_mode: "disable" },
  })
  const fromSqlite = (): StorageDraft => ({ ...sqliteSaved, sql: { ...sqliteSaved.sql, ...switchSqlEngine(sqliteSaved.sql, "postgresql"), input_mode: "dsn" } })

  it("requires a URL after switching from SQLite, so an empty URL never reaches the server", () => {
    const draft = fromSqlite()
    expect(validateSql(draft.sql).dsn).toBe("Enter a connection URL")
    expect(pillarChanges(sqliteSaved, draft).sql).toBe(1)
  })

  it("rejects a URL for another engine", () => {
    expect(validateSql({ ...fromSqlite().sql, dsn: "mysql://u:p@db/x" }).dsn).toBe("Paste a single-line postgresql:// URL")
  })

  it("sends the URL with the deployment toggle, never the hidden fields-mode password or clear", () => {
    const sql = { ...saved().sql, input_mode: "dsn" as const, dsn: " postgresql://app:pw@db/polyweb ", deployment_mode: "local" as const, password: "typed", clear_password: true }
    expect(validateSql(sql)).toEqual({})
    expect(buildSqlPayload(sql)).toEqual({ engine: "postgresql", deployment_mode: "local", dsn: "postgresql://app:pw@db/polyweb", pool_size: 10, connect_timeout_seconds: 10 })
  })

  it("counts the pasted URL and the deployment toggle, but not the mode switch itself", () => {
    const toggled = withDraft((d) => ({ ...d, sql: { ...d.sql, input_mode: "dsn" } }))
    expect(pillarChanges(saved(), toggled).sql).toBe(0)
    const pasted = withDraft((d) => ({ ...d, sql: { ...d.sql, input_mode: "dsn", dsn: "postgresql://app:pw@db/polyweb", deployment_mode: "local" } }))
    expect(pillarChanges(saved(), pasted).sql).toBe(2)
    expect(buildStorageUpdate(4, pasted, pillarChanges(saved(), pasted))).toEqual({
      expected_revision: 4, sql: { engine: "postgresql", deployment_mode: "local", dsn: "postgresql://app:pw@db/polyweb", pool_size: 10, connect_timeout_seconds: 10 },
    })
  })
})
