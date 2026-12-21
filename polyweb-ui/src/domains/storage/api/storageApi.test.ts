import { afterEach, describe, expect, it, vi } from "vitest"
import { getStorageConfig, testStorageConnection, updateStorageConfig } from "@/domains/storage/api/storageApi"
import type { StorageConfigResponse, StorageConfigUpdate } from "@/domains/storage/model/storageTypes"
import { err, installFetchStub, ok } from "@/test/fetchMock"

const CATALOG = [
  { engine: "sqlite", label: "Embedded SQLite", status: "supported", supports_local: true, supports_cloud: false, requires_endpoint: false, description: "Local SQLite vectors." },
  { engine: "qdrant", label: "Qdrant", status: "supported", supports_local: true, supports_cloud: true, requires_endpoint: true, description: "Local HTTP or Qdrant Cloud HTTPS." },
  { engine: "pinecone", label: "Pinecone", status: "adapter_ready", supports_local: false, supports_cloud: true, requires_endpoint: true, description: "Managed Pinecone slot." },
]

const WIRE: StorageConfigResponse = {
  revision: 4,
  cache_revision: 2,
  allow_private_endpoints: false,
  sql: {
    engine: "postgresql", deployment_mode: "cloud", host: "db.neon.tech", port: 5432, database: "polyweb", username: "app", ssl_mode: "require",
    pool_size: 10, connect_timeout_seconds: 10, password_configured: true, active_engine: "sqlite", configured_engine: "postgresql",
    restart_required: true, redacted_dsn: "postgresql://app:***@db.neon.tech:5432/polyweb?sslmode=require",
  },
  vector: {
    engine: "qdrant", deployment_mode: "local", endpoint_url: "http://qdrant:6333", collection_name: "polyweb_semantic_cache", tls_verify: true, timeout_seconds: 5,
    embedding_fingerprint: "jina:512", effective_collection_name: "polyweb_semantic_cache_a1b2c3d4", api_key_configured: false,
    available_engines: CATALOG as StorageConfigResponse["vector"]["available_engines"],
  },
  otel: {
    mode: "dual", deployment_mode: "cloud", endpoint_url: "https://otlp.example.com", protocol: "otlp_http", sampling_ratio: 0.25,
    default_trace_capture: "metadata", retention_days: 30, batch_export_interval_ms: 5000, api_key_configured: true, auth_headers_configured: false,
  },
}

afterEach(() => vi.unstubAllGlobals())

describe("storageApi", () => {
  it("decodes all three pillars of GET config and drops unknown keys", async () => {
    const stub = installFetchStub(() => ok({ ...WIRE, extra: 1, sql: { ...WIRE.sql, secret_dsn: "postgresql://app:hunter2@db" } }))
    const loaded = await getStorageConfig()
    expect(stub.requests[0]?.url).toBe("/api/v1/system/storage/config")
    expect(stub.requests[0]?.method).toBe("GET")
    expect(loaded).toEqual(WIRE)
    expect(JSON.stringify(loaded)).not.toContain("hunter2")
    expect(loaded.vector.available_engines.map((e) => [e.engine, e.status])).toEqual([["sqlite", "supported"], ["qdrant", "supported"], ["pinecone", "adapter_ready"]])
  })

  it("keeps optional connection fields as null and skips unreadable catalog rows", async () => {
    installFetchStub(() => ok({
      ...WIRE,
      sql: { ...WIRE.sql, engine: "sqlite", host: null, port: null, username: null },
      vector: { ...WIRE.vector, endpoint_url: null, effective_collection_name: "  ", available_engines: [...CATALOG, { engine: "faiss", label: "FAISS" }] },
    }))
    const loaded = await getStorageConfig()
    expect(loaded.sql.host).toBeNull()
    expect(loaded.sql.port).toBeNull()
    expect(loaded.vector.endpoint_url).toBeNull()
    expect(loaded.vector.effective_collection_name).toBeNull()
    expect(loaded.vector.available_engines).toHaveLength(3)
  })

  it.each([
    ["an unknown SQL engine", { ...WIRE, sql: { ...WIRE.sql, engine: "oracle" } }],
    ["a dropped MySQL engine", { ...WIRE, sql: { ...WIRE.sql, engine: "mysql" } }],
    ["an unknown OTel mode", { ...WIRE, otel: { ...WIRE.otel, mode: "kafka" } }],
    ["a missing revision", { ...WIRE, revision: undefined }],
    ["a non-boolean restart flag", { ...WIRE, sql: { ...WIRE.sql, restart_required: "yes" } }],
  ])("rejects %s at the boundary", async (_label, payload) => {
    installFetchStub(() => ok(payload))
    await expect(getStorageConfig()).rejects.toThrow(/storage config could not be read/i)
  })

  it("sends the exact PUT payload with only the changed pillars and write-only secrets", async () => {
    const stub = installFetchStub(() => ok({ ...WIRE, revision: 5 }))
    const update: StorageConfigUpdate = {
      expected_revision: 4,
      sql: { engine: "postgresql", dsn: "postgresql://app:pw@db:5432/polyweb", pool_size: 20, connect_timeout_seconds: 10 },
      otel: { ...WIRE.otel, mode: "otlp", clear_api_key: true, auth_headers: "x-team: abc" },
    }
    const saved = await updateStorageConfig(update)
    expect(saved.revision).toBe(5)
    expect(stub.requests[0]?.method).toBe("PUT")
    expect(stub.requests[0]?.body).toEqual(update)
  })

  it("surfaces a 409 revision conflict to the caller", async () => {
    installFetchStub(() => err(409, { detail: { code: "SETTINGS_CONFLICT", message: "revision changed" } }))
    await expect(updateStorageConfig({ expected_revision: 1, vector: { ...WIRE.vector, api_key: "k" } })).rejects.toMatchObject({ status: 409 })
  })

  it("posts a pillar probe and decodes SQL schema and server facts", async () => {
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
    expect(result.details.otlp_reachable).toBeNull()
  })

  it("decodes OTel export probe facts and tolerates a missing details object", async () => {
    installFetchStub((req) => (req.body as { pillar: string }).pillar === "otel"
      ? ok({ ok: true, pillar: "otel", latency_ms: 3, error: null, tested_at: "2026-12-18T10:00:00Z", details: { mode: "dual", protocol: "otlp_http", local_store_ok: true, otlp_reachable: true, http_status: 200 } })
      : ok({ ok: true, pillar: "vector", latency_ms: 1, error: null, tested_at: "2026-12-18T10:00:00Z" }))
    const otel = await testStorageConnection({ pillar: "otel" })
    expect(otel.details).toMatchObject({ mode: "dual", protocol: "otlp_http", local_store_ok: true, otlp_reachable: true, http_status: 200 })
    const vector = await testStorageConnection({ pillar: "vector" })
    expect(vector.details.effective_collection_name).toBeNull()
    expect(vector.error).toBeNull()
  })

  it("rejects a probe response with an unknown pillar", async () => {
    installFetchStub(() => ok({ ok: true, pillar: "redis", latency_ms: 1, error: null, tested_at: "2026-12-18T10:00:00Z", details: {} }))
    await expect(testStorageConnection({ pillar: "sql" })).rejects.toThrow(/storage connection test/i)
  })
})
