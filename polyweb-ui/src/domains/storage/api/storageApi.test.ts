import { afterEach, describe, expect, it, vi } from "vitest"
import { getStorageConfig, testStorageConnection, updateStorageConfig } from "@/domains/storage/api/storageApi"
import type { StorageConfigResponse, StorageConfigUpdate } from "@/domains/storage/model/storageTypes"
import { err, installFetchStub, ok } from "@/test/fetchMock"

const WIRE: StorageConfigResponse = {
  revision: 4,
  cache_revision: 2,
  allow_private_endpoints: false,
  sql: {
    engine: "postgresql", deployment_mode: "cloud", host: "db.neon.tech", port: 5432, database: "polyweb", username: "app", ssl_mode: "require",
    pool_size: 10, connect_timeout_seconds: 10, password_configured: true, active_engine: "sqlite", configured_engine: "postgresql",
    restart_required: true, redacted_dsn: "postgresql://app:***@db.neon.tech:5432/polyweb?sslmode=require",
  },
}

afterEach(() => vi.unstubAllGlobals())

describe("storageApi", () => {
  it("decodes SQL GET config and drops unknown keys", async () => {
    const stub = installFetchStub(() => ok({ ...WIRE, extra: 1, sql: { ...WIRE.sql, secret_dsn: "postgresql://app:hunter2@db" } }))
    const loaded = await getStorageConfig()
    expect(stub.requests[0]?.url).toBe("/api/v1/system/storage/config")
    expect(stub.requests[0]?.method).toBe("GET")
    expect(loaded).toEqual(WIRE)
    expect(JSON.stringify(loaded)).not.toContain("hunter2")
  })

  it("keeps optional SQL connection fields as null", async () => {
    installFetchStub(() => ok({
      ...WIRE,
      sql: { ...WIRE.sql, engine: "sqlite", host: null, port: null, username: null },
    }))
    const loaded = await getStorageConfig()
    expect(loaded.sql.host).toBeNull()
    expect(loaded.sql.port).toBeNull()
    expect(loaded.sql.username).toBeNull()
  })

  it.each([
    ["an unknown SQL engine", { ...WIRE, sql: { ...WIRE.sql, engine: "oracle" } }],
    ["a dropped MySQL engine", { ...WIRE, sql: { ...WIRE.sql, engine: "mysql" } }],
    ["a missing revision", { ...WIRE, revision: undefined }],
    ["a non-boolean restart flag", { ...WIRE, sql: { ...WIRE.sql, restart_required: "yes" } }],
  ])("rejects %s at the boundary", async (_label, payload) => {
    installFetchStub(() => ok(payload))
    await expect(getStorageConfig()).rejects.toThrow(/storage config could not be read/i)
  })

  it("sends the exact PUT payload with only the changed SQL pillar and write-only secrets", async () => {
    const stub = installFetchStub(() => ok({ ...WIRE, revision: 5 }))
    const update: StorageConfigUpdate = {
      expected_revision: 4,
      sql: { engine: "postgresql", dsn: "postgresql://app:pw@db:5432/polyweb", pool_size: 20, connect_timeout_seconds: 10 },
    }
    const saved = await updateStorageConfig(update)
    expect(saved.revision).toBe(5)
    expect(stub.requests[0]?.method).toBe("PUT")
    expect(stub.requests[0]?.body).toEqual(update)
  })

  it("surfaces a 409 revision conflict to the caller", async () => {
    installFetchStub(() => err(409, { detail: { code: "SETTINGS_CONFLICT", message: "revision changed" } }))
    await expect(updateStorageConfig({ expected_revision: 1, sql: { engine: "sqlite", database: "polyweb.db" } })).rejects.toMatchObject({ status: 409 })
  })

  it("posts a SQL pillar probe and decodes schema and server facts", async () => {
    const stub = installFetchStub(() => ok({
      ok: false, pillar: "sql", latency_ms: 12.5, error: "Alembic schema mismatch: unversioned != 0042", tested_at: "2026-12-18T10:00:00Z",
      details: { engine: "postgresql", reachable: true, permissions_ok: true, alembic_revision: null, alembic_head: "0042", schema_compatible: false, server_version: "16.2", restart_required: true },
    }))
    const result = await testStorageConnection({ pillar: "sql", sql: { engine: "postgresql", host: "db", database: "polyweb", password: "pw" } })
    expect(stub.requests[0]?.url).toBe("/api/v1/system/storage/test-connection")
    expect(stub.requests[0]?.body).toEqual({ pillar: "sql", sql: { engine: "postgresql", host: "db", database: "polyweb", password: "pw" } })
    expect(result.ok).toBe(false)
    expect(result.error).toMatch(/schema mismatch/)
    expect(result.details).toMatchObject({ reachable: true, permissions_ok: true, alembic_revision: null, alembic_head: "0042", schema_compatible: false, server_version: "16.2" })
  })

  it("rejects a probe response with an unknown pillar", async () => {
    installFetchStub(() => ok({ ok: true, pillar: "redis", latency_ms: 1, error: null, tested_at: "2026-12-18T10:00:00Z", details: {} }))
    await expect(testStorageConnection({ pillar: "sql" })).rejects.toThrow(/storage connection test/i)
  })
})
