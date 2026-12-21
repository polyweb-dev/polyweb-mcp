import { describe, expect, it } from "vitest"
import type { StorageConfigResponse, VectorEngineOption } from "@/domains/storage"
import {
  buildProbeRequest, buildSqlPayload, buildStorageUpdate, buildVectorPayload, draftFromConfig, parseBounded, pillarChanges, previewCollection,
  switchSqlEngine, validateSql, validateVector, type StorageDraft,
} from "./storageForm"

const ENGINES: VectorEngineOption[] = [
  { engine: "sqlite", label: "Embedded SQLite", status: "supported", supports_local: true, supports_cloud: false, requires_endpoint: false, description: "" },
  { engine: "qdrant", label: "Qdrant", status: "supported", supports_local: true, supports_cloud: true, requires_endpoint: true, description: "" },
  { engine: "pinecone", label: "Pinecone", status: "adapter_ready", supports_local: false, supports_cloud: true, requires_endpoint: true, description: "" },
]

const CONFIG: StorageConfigResponse = {
  revision: 4,
  cache_revision: 1,
  allow_private_endpoints: false,
  sql: {
    engine: "postgresql", deployment_mode: "cloud", host: "db.neon.tech", port: 5432, database: "polyweb", username: "app", ssl_mode: "require", pool_size: 10,
    connect_timeout_seconds: 10, password_configured: true, active_engine: "postgresql", configured_engine: "postgresql", restart_required: false,
    redacted_dsn: "postgresql://app:***@db.neon.tech:5432/polyweb?sslmode=require",
  },
  vector: {
    engine: "qdrant", deployment_mode: "local", endpoint_url: "http://qdrant:6333", collection_name: "polyweb_semantic_cache", tls_verify: true, timeout_seconds: 5,
    embedding_fingerprint: "jina:512", effective_collection_name: "polyweb_semantic_cache_a1b2", api_key_configured: true, available_engines: ENGINES,
  },
}

const saved = (): StorageDraft => draftFromConfig(CONFIG)
const withDraft = (patch: (d: StorageDraft) => StorageDraft): StorageDraft => patch(saved())

describe("vector pillar: hidden endpoint fields", () => {
  const sqlite = withDraft((d) => ({
    ...d, vector: { ...d.vector, engine: "sqlite", deployment_mode: "cloud", endpoint_url: "not a url", collection_name: "..bad", timeout_seconds: "999", api_key: "k", clear_api_key: false },
  }))

  it("never validates the Qdrant fields once SQLite unmounts them", () => {
    expect(validateVector(sqlite.vector, ENGINES)).toEqual({})
  })

  it("sends only the engine and a local deployment, dropping the stale endpoint and typed key", () => {
    expect(buildVectorPayload(sqlite.vector)).toEqual({ engine: "sqlite", deployment_mode: "local" })
    expect(buildProbeRequest("vector", sqlite)).toEqual({ pillar: "vector", vector: { engine: "sqlite", deployment_mode: "local" } })
  })

  it("counts the engine switch as the only change and attaches expected_cache_revision on vector updates", () => {
    const changes = pillarChanges(saved(), sqlite)
    expect(changes).toEqual({ sql: 0, vector: 1 })
    expect(buildStorageUpdate(4, sqlite, changes, 7)).toEqual({
      expected_revision: 4, expected_cache_revision: 7, vector: { engine: "sqlite", deployment_mode: "local" },
    })
  })

  it("still validates every field while Qdrant is active, in plain language for roadmap engines", () => {
    const qdrant = { ...sqlite.vector, engine: "qdrant" as const }
    expect(Object.keys(validateVector(qdrant, ENGINES)).sort()).toEqual(["collection_name", "endpoint_url", "timeout_seconds"])
    expect(validateVector({ ...saved().vector, engine: "pinecone" }, ENGINES).engine).toBe("This vector engine is coming soon and cannot be activated yet")
  })
})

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

describe("SQL pillar: basics and clear_password in fields mode", () => {
  it("parses bounded whole and decimal numbers", () => {
    expect(parseBounded("10", 1, 200)).toBe(10)
    expect(parseBounded("10.5", 1, 200)).toBeNull()
    expect(parseBounded("0.5", 0, 1, false)).toBe(0.5)
    expect(parseBounded(" ", 1, 200)).toBeNull()
  })

  it("validates database name, pool size, and connect timeout and resets SQLite -> PostgreSQL", () => {
    expect(validateSql({ ...saved().sql, database: "  ", pool_size: "0", connect_timeout_seconds: "999" })).toEqual({
      database: "Enter the database name",
      pool_size: "Enter a whole number from 1 to 200",
      connect_timeout_seconds: "Enter a whole number from 1 to 120",
    })
    const sqliteDraft = { ...saved().sql, engine: "sqlite" as const, database: "polyweb.db", ssl_mode: "disable" as const }
    expect(switchSqlEngine(sqliteDraft, "postgresql")).toEqual({ engine: "postgresql", database: "", ssl_mode: "prefer" })
    expect(buildStorageUpdate(4, saved(), pillarChanges(saved(), saved()))).toEqual({ expected_revision: 4 })
  })

  it("sends clear_password in fields mode and counts it as an unsaved change", () => {
    const clearing = withDraft((d) => ({ ...d, sql: { ...d.sql, clear_password: true, password: "ignored" } }))
    expect(pillarChanges(saved(), clearing).sql).toBe(2)
    const payload = buildSqlPayload(clearing.sql)
    expect(payload.clear_password).toBe(true)
    expect(payload).not.toHaveProperty("password")
  })
})

describe("previewCollection", () => {
  it("previews the suffixed collection only for a valid base name", () => {
    expect(previewCollection("polyweb_semantic_cache", "team", "polyweb_semantic_cache_a1b2")).toBe("team_a1b2")
    expect(previewCollection("polyweb_semantic_cache", "team..x", "polyweb_semantic_cache_a1b2")).toBeNull()
    expect(previewCollection("polyweb_semantic_cache", "-bad", "polyweb_semantic_cache_a1b2")).toBeNull()
  })
})
