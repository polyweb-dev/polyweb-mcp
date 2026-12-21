import { describe, expect, it } from "vitest"
import type { StorageConfigResponse } from "@/domains/storage"
import {
  buildSqlPayload, buildStorageUpdate, draftFromConfig, parseBounded, pillarChanges,
  switchSqlEngine, validateSql, type StorageDraft,
} from "./storageForm"

const CONFIG: StorageConfigResponse = {
  revision: 4,
  cache_revision: 1,
  allow_private_endpoints: false,
  sql: {
    engine: "postgresql", deployment_mode: "cloud", host: "db.neon.tech", port: 5432, database: "polyweb", username: "app", ssl_mode: "require", pool_size: 10,
    connect_timeout_seconds: 10, password_configured: true, active_engine: "postgresql", configured_engine: "postgresql", restart_required: false,
    redacted_dsn: "postgresql://app:***@db.neon.tech:5432/polyweb?sslmode=require",
  },
}

const saved = (): StorageDraft => draftFromConfig(CONFIG)
const withDraft = (patch: (d: StorageDraft) => StorageDraft): StorageDraft => patch(saved())

describe("SQL pillar basics", () => {
  it("parses bounded whole and decimal numbers", () => {
    expect(parseBounded("10", 1, 200)).toBe(10)
    expect(parseBounded("10.5", 1, 200)).toBeNull()
    expect(parseBounded("0.5", 0, 1, false)).toBe(0.5)
    expect(parseBounded(" ", 1, 200)).toBeNull()
  })

  it("validates database name, pool size, and connect timeout", () => {
    expect(validateSql({ ...saved().sql, database: "  ", pool_size: "0", connect_timeout_seconds: "999" })).toEqual({
      database: "Enter the database name",
      pool_size: "Enter a whole number from 1 to 200",
      connect_timeout_seconds: "Enter a whole number from 1 to 120",
    })
  })

  it("switches cleanly between SQLite and server engines without mutating hidden TLS or deployment fields", () => {
    const switched = withDraft((d) => ({ ...d, sql: { ...d.sql, ...switchSqlEngine(d.sql, "sqlite") } }))
    expect(validateSql(switched.sql)).toEqual({})
    expect(buildSqlPayload(switched.sql)).toEqual({ engine: "sqlite", deployment_mode: "local", database: "polyweb.db", pool_size: 10, connect_timeout_seconds: 10 })
    expect(pillarChanges(saved(), switched).sql).toBe(3)

    const backToPg = { ...switched.sql, ...switchSqlEngine(switched.sql, "postgresql") }
    expect(backToPg.database).toBe("")
    expect(backToPg.ssl_mode).toBe("require")
    expect(validateSql(backToPg).database).toBe("Enter the database name")
    const restored = { ...saved(), sql: { ...backToPg, database: "polyweb" } }
    expect(pillarChanges(saved(), restored).sql).toBe(0)
  })

  it("omits SQL from the update when unchanged and sends only rendered server fields when edited", () => {
    expect(buildStorageUpdate(4, saved(), pillarChanges(saved(), saved()))).toEqual({ expected_revision: 4 })
    const edited = withDraft((d) => ({ ...d, sql: { ...d.sql, pool_size: "25" } }))
    expect(buildStorageUpdate(4, edited, pillarChanges(saved(), edited))).toEqual({
      expected_revision: 4,
      sql: { engine: "postgresql", database: "polyweb", pool_size: 25, connect_timeout_seconds: 10 },
    })
  })
})
