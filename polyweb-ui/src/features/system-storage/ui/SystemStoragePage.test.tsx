import { afterEach, describe, expect, it, vi } from "vitest"
import { render, screen, waitFor, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { MemoryRouter, useLocation } from "react-router"
import App from "@/App"
import type { StorageConfigResponse } from "@/domains/storage"
import { SystemStoragePage } from "@/features/system-storage"
import { answerWorkspaceAccess, projectFixture } from "@/test/accessFixtures"
import { systemCacheConfigFixture } from "@/test/cacheFixtures"
import { adminAccountFixture, agentAccountFixture } from "@/test/authFixtures"
import { installFakeChannel, installImmediateLocks, removeLocks } from "@/test/browserStubs"
import { err, installAuthStub, installFetchStub, ok, type RecordedRequest } from "@/test/fetchMock"

type View = StorageConfigResponse
const CATALOG: View["vector"]["available_engines"] = [
  { engine: "sqlite", label: "Embedded SQLite", status: "supported", supports_local: true, supports_cloud: false, requires_endpoint: false, description: "Local SQLite vectors." },
  { engine: "qdrant", label: "Qdrant", status: "supported", supports_local: true, supports_cloud: true, requires_endpoint: true, description: "Local HTTP or Qdrant Cloud HTTPS." },
  { engine: "pgvector", label: "pgvector", status: "adapter_ready", supports_local: true, supports_cloud: true, requires_endpoint: true, description: "PostgreSQL pgvector slot." },
  { engine: "pinecone", label: "Pinecone", status: "adapter_ready", supports_local: false, supports_cloud: true, requires_endpoint: true, description: "Managed Pinecone slot." },
  { engine: "weaviate", label: "Weaviate", status: "adapter_ready", supports_local: true, supports_cloud: true, requires_endpoint: true, description: "Local/Cloud Weaviate slot." },
  { engine: "milvus", label: "Milvus", status: "adapter_ready", supports_local: true, supports_cloud: true, requires_endpoint: true, description: "Local/Cloud Milvus slot." },
]

function fixture(over: { revision?: number; cache_revision?: number; allow_private_endpoints?: boolean; sql?: Partial<View["sql"]>; vector?: Partial<View["vector"]>; otel?: Partial<View["otel"]> } = {}): View {
  return {
    revision: over.revision ?? 1,
    cache_revision: over.cache_revision ?? 0,
    allow_private_endpoints: over.allow_private_endpoints ?? false,
    sql: {
      engine: "sqlite", deployment_mode: "local", host: null, port: null, database: "polyweb.db", username: null, ssl_mode: "disable", pool_size: 10,
      connect_timeout_seconds: 10, password_configured: false, active_engine: "sqlite", configured_engine: "sqlite", restart_required: false,
      redacted_dsn: "sqlite:///polyweb.db", ...over.sql,
    },
    vector: {
      engine: "qdrant", deployment_mode: "local", endpoint_url: "http://qdrant:6333", collection_name: "polyweb_semantic_cache", tls_verify: true, timeout_seconds: 5,
      embedding_fingerprint: "jina:512", effective_collection_name: "polyweb_semantic_cache_a1b2c3d4", api_key_configured: false, available_engines: CATALOG, ...over.vector,
    },
    otel: {
      mode: "local", deployment_mode: "local", endpoint_url: null, protocol: "otlp_http", sampling_ratio: 1, default_trace_capture: "full", retention_days: 30,
      batch_export_interval_ms: 5000, api_key_configured: true, auth_headers_configured: false, ...over.otel,
    },
  }
}

const CONFIG = "/api/v1/system/storage/config"
const PROBE = "/api/v1/system/storage/test-connection"
const CACHE_CONFIG = "/api/v1/system/cache/config"
type Handler = (req: RecordedRequest) => Response | undefined

const policySlot = (reloadToken: number) => <section aria-label="Cache policy slot" data-reload-token={reloadToken} />
const slotToken = () => screen.getByRole("region", { name: "Cache policy slot" }).getAttribute("data-reload-token")

function setup(initial: View, handler: Handler = () => undefined, entry = "/system/storage") {
  const user = userEvent.setup()
  const stub = installFetchStub((req) => handler(req) ?? (req.url === CONFIG && req.method === "GET" ? ok(initial) : err(404, { detail: "unexpected" })))
  render(<MemoryRouter initialEntries={[entry]}><SystemStoragePage renderCachePolicy={policySlot} modelsPath="/system/models" /><LocationProbe /></MemoryRouter>)
  return { user, stub, puts: () => stub.requestsTo(CONFIG).filter((r) => r.method === "PUT"), probes: () => stub.requestsTo(PROBE) }
}
const saveBar = () => screen.getByRole("region", { name: "Unsaved changes" })
const openTab = async (user: ReturnType<typeof userEvent.setup>, name: string) => user.click(screen.getByRole("tab", { name }))

function LocationProbe() {
  const { pathname, search } = useLocation()
  return <div data-testid="location">{pathname}{search}</div>
}

afterEach(() => {
  removeLocks()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe("SystemStoragePage", () => {
  it("shows three pillar tabs, the scrubbed saved DSN, the cutover warning, and the composed cache policy", async () => {
    setup(fixture({ sql: {
      engine: "postgresql", deployment_mode: "cloud", host: "db.neon.tech", port: 5432, database: "polyweb", username: "app", ssl_mode: "require",
      password_configured: true, configured_engine: "postgresql", restart_required: true, redacted_dsn: "postgresql://app:***@db.neon.tech:5432/polyweb?sslmode=require",
    } }))
    await screen.findByRole("heading", { name: "Storage" })
    expect(screen.getAllByRole("tab").map((tab) => tab.textContent)).toEqual(["SQL database", "Vector storage", "Logs & traces"])
    expect(screen.getByText("postgresql://app:***@db.neon.tech:5432/polyweb?sslmode=require")).toBeInTheDocument()
    expect(screen.getByText(/Restart required\. Polyweb still runs on Embedded SQLite; restart it to cut over to PostgreSQL/)).toBeInTheDocument()
    expect(screen.getByRole("radio", { name: /^PostgreSQL/ })).toBeChecked()
    expect(screen.getByRole("button", { name: "Cloud" })).toHaveAttribute("aria-pressed", "true")
    expect(screen.getByLabelText("Host")).toHaveValue("db.neon.tech")
    expect(screen.getByText("Stored in vault")).toBeInTheDocument()
    expect(screen.getByLabelText("Password")).toHaveValue("")
    expect(slotToken()).toBe("0")
    expect(screen.queryByRole("link", { name: "Open cache maintenance" })).toBeNull()
    expect(screen.queryByRole("status", { name: "Cache settings moved" })).toBeNull()
    expect(screen.queryByRole("region", { name: "Unsaved changes" })).toBeNull()
  })

  it("shows same-engine restart copy, omits permissions/schema on unreachable SQL probes, and discards unsaved edits", async () => {
    const { user } = setup(
      fixture({ sql: {
        engine: "postgresql", active_engine: "postgresql", configured_engine: "postgresql", host: "db.neon.tech", database: "polyweb", restart_required: true,
        redacted_dsn: "postgresql://db.neon.tech:5432/polyweb?sslmode=prefer",
      } }),
      (req) => req.url !== PROBE ? undefined : ok({
        ok: false, pillar: "sql", latency_ms: 4, error: "[Errno 111] Connection refused", tested_at: "2026-12-18T10:00:00Z",
        details: { reachable: false, permissions_ok: false, alembic_revision: null, alembic_head: "0042", schema_compatible: false, server_version: null, restart_required: true },
      }),
    )
    await screen.findByRole("heading", { name: "Storage" })
    expect(screen.getByText("Restart required. Restart Polyweb to apply the updated PostgreSQL connection")).toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Test connection" }))
    expect(await screen.findByRole("alert")).toHaveTextContent("[Errno 111] Connection refused")
    const facts = screen.getByLabelText("Test connection results")
    expect(facts).toHaveTextContent("Unreachable")
    expect(facts).not.toHaveTextContent("Schema permissions")
    expect(facts).not.toHaveTextContent("unversioned")

    const pool = screen.getByLabelText("Pool size")
    await user.clear(pool)
    await user.type(pool, "42")
    expect(saveBar()).toHaveTextContent("1 unsaved change")
    await user.click(within(saveBar()).getByRole("button", { name: "Discard" }))
    expect(screen.getByLabelText("Pool size")).toHaveValue(10)
    expect(screen.queryByRole("region", { name: "Unsaved changes" })).toBeNull()
  })

  it("saves structured PostgreSQL fields with a write-only password, sending only the SQL pillar", async () => {
    const saved = fixture({ revision: 2, sql: { engine: "postgresql", host: "db.internal", database: "polyweb", username: "app", ssl_mode: "require", password_configured: true, configured_engine: "postgresql", restart_required: true, redacted_dsn: "postgresql://app:***@db.internal:5432/polyweb?sslmode=require" } })
    const { user, puts } = setup(fixture(), (req) => (req.method === "PUT" ? ok(saved) : undefined))
    await screen.findByRole("heading", { name: "Storage" })
    expect(screen.getByLabelText("Database file")).toHaveValue("polyweb.db")

    await user.click(screen.getByRole("radio", { name: /^PostgreSQL/ }))
    expect(screen.queryByRole("radio", { name: /^MySQL/ })).toBeNull()
    expect(screen.getByText(/Saving makes PostgreSQL the configured database\. Polyweb keeps running on Embedded SQLite/)).toBeInTheDocument()
    // Deferred validation: switching to PostgreSQL does not eagerly mark empty fields invalid until blur/edit/save.
    expect(screen.getByLabelText("Host")).not.toHaveAttribute("aria-invalid", "true")
    expect(screen.getByLabelText("Database")).not.toHaveAttribute("aria-invalid", "true")
    expect(screen.getByText(/POLYWEB_ALLOW_PRIVATE_ENDPOINTS=true/)).toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Cloud" }))
    expect(screen.queryByText(/POLYWEB_ALLOW_PRIVATE_ENDPOINTS=true/)).toBeNull()
    await user.click(screen.getByRole("button", { name: "Local" }))
    expect(screen.getByText(/POLYWEB_ALLOW_PRIVATE_ENDPOINTS=true/)).toBeInTheDocument()
    await user.click(screen.getByLabelText("Host"))
    await user.tab()
    expect(screen.getByLabelText("Host")).toHaveAttribute("aria-invalid", "true")
    await user.type(screen.getByLabelText("Host"), "db.internal")
    await user.type(screen.getByLabelText("Database"), "polyweb")
    await user.type(screen.getByLabelText("Username"), "app")
    await user.type(screen.getByLabelText("Password"), "s3cret")
    await user.click(screen.getByRole("combobox", { name: "SSL/TLS mode" }))
    await user.click(screen.getByRole("option", { name: /^Require/ }))
    expect(saveBar()).toHaveTextContent("6 unsaved changes")

    await user.click(within(saveBar()).getByRole("button", { name: "Save changes" }))
    await screen.findByText("Storage settings saved. Restart Polyweb to cut over to the new SQL database")
    expect(puts()).toHaveLength(1)
    expect(puts()[0]?.body).toEqual({
      expected_revision: 1,
      sql: { engine: "postgresql", deployment_mode: "local", host: "db.internal", port: null, database: "polyweb", username: "app", ssl_mode: "require", pool_size: 10, connect_timeout_seconds: 10, password: "s3cret" },
    })
    expect(screen.getByLabelText("Password")).toHaveValue("")
    expect(screen.getByText(/Restart required\./)).toBeInTheDocument()
    expect(screen.queryByRole("region", { name: "Unsaved changes" })).toBeNull()
  })

  it("accepts a pasted connection URL, rejects a scheme for another engine, and never saves an invalid draft", async () => {
    const base = fixture({ sql: { engine: "postgresql", host: "db", database: "polyweb", ssl_mode: "prefer", active_engine: "postgresql", configured_engine: "postgresql" } })
    const { user, puts } = setup(base, (req) => (req.method === "PUT" ? ok(fixture({ revision: 2, sql: base.sql })) : undefined))
    await screen.findByRole("heading", { name: "Storage" })
    await user.click(screen.getByRole("button", { name: "Connection URL" }))
    expect(screen.queryByLabelText("Host")).toBeNull()

    const dsn = screen.getByLabelText("Connection URL")
    expect(dsn).toHaveAttribute("type", "password")
    await user.type(dsn, "mysql://app:pw@db/polyweb")
    expect(screen.getByText("Paste a single-line postgresql:// URL")).toBeInTheDocument()
    expect(saveBar()).toHaveTextContent("1 field to fix")
    await user.click(within(saveBar()).getByRole("button", { name: "Save changes" }))
    expect(await screen.findByText("Fix the highlighted fields before saving")).toBeInTheDocument()
    expect(puts()).toHaveLength(0)

    await user.clear(dsn)
    await user.type(dsn, "postgresql://app:pw@db.neon.tech/polyweb?sslmode=require")
    await user.click(within(saveBar()).getByRole("button", { name: "Save changes" }))
    await screen.findByText("Storage settings saved")
    expect(puts()[0]?.body).toEqual({
      expected_revision: 1, sql: { engine: "postgresql", deployment_mode: "local", dsn: "postgresql://app:pw@db.neon.tech/polyweb?sslmode=require", pool_size: 10, connect_timeout_seconds: 10 },
    })
  })

  it("runs the SQL pre-flight probe on the draft and shows reachability, permissions, schema, and server facts", async () => {
    const { user, probes } = setup(fixture(), (req) => req.url !== PROBE ? undefined : ok({
      ok: false, pillar: "sql", latency_ms: 8, error: "Alembic schema mismatch: unversioned != 0042", tested_at: "2026-12-18T10:00:00Z",
      details: { reachable: true, permissions_ok: true, alembic_revision: null, alembic_head: "0042", schema_compatible: false, server_version: "PostgreSQL 16.2", restart_required: true },
    }))
    await screen.findByRole("heading", { name: "Storage" })
    await user.click(screen.getByRole("radio", { name: /^PostgreSQL/ }))
    await user.type(screen.getByLabelText("Host"), "db")
    await user.type(screen.getByLabelText("Database"), "polyweb")
    await user.click(screen.getByRole("button", { name: "Test connection" }))

    expect(await screen.findByRole("alert")).toHaveTextContent("Alembic schema mismatch: unversioned != 0042")
    expect(probes()[0]?.body).toEqual({ pillar: "sql", sql: { engine: "postgresql", deployment_mode: "local", host: "db", port: null, database: "polyweb", username: null, ssl_mode: "prefer", pool_size: 10, connect_timeout_seconds: 10 } })
    const facts = screen.getByLabelText("Test connection results")
    expect(facts).toHaveTextContent("Reachable")
    expect(facts).toHaveTextContent("Granted")
    expect(facts).toHaveTextContent("unversioned (head 0042)")
    expect(within(facts).getByText("unversioned (head 0042)")).toHaveClass("font-mono")
    expect(facts).toHaveTextContent("PostgreSQL 16.2")
    expect(facts).toHaveTextContent("Restart to cut over")

    await user.type(screen.getByLabelText("Host"), "2")
    expect(screen.queryByText(/Alembic schema mismatch/)).toBeNull()
  })

  it("lists adapter-ready vector engines as disabled roadmap cards and saves only the Qdrant pillar with a preview of the effective collection", async () => {
    const { user, puts } = setup(fixture(), (req) => (req.method === "PUT" ? ok(fixture({ revision: 2, vector: { deployment_mode: "cloud", collection_name: "team_cache", api_key_configured: true } })) : undefined))
    await screen.findByRole("heading", { name: "Storage" })
    await openTab(user, "Vector storage")

    for (const name of [/^pgvector/, /^Pinecone/, /^Weaviate/, /^Milvus/]) {
      const radio = screen.getByRole("radio", { name })
      expect(radio).toBeDisabled()
      expect(radio.closest("label")).toHaveTextContent("Coming soon")
    }
    expect(screen.getByRole("radio", { name: /^Qdrant/ })).toBeChecked()
    expect(screen.getByText("polyweb_semantic_cache_a1b2c3d4")).toBeInTheDocument()

    const collection = screen.getByLabelText("Collection name")
    await user.clear(collection)
    await user.type(collection, "team_cache")
    expect(screen.getByText("team_cache_a1b2c3d4")).toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Cloud" }))
    await user.type(screen.getByLabelText("API key"), "qdrant-key")
    await user.click(screen.getByRole("switch", { name: "Verify TLS certificates" }))
    expect(saveBar()).toHaveTextContent("4 unsaved changes")

    await user.click(within(saveBar()).getByRole("button", { name: "Save changes" }))
    await screen.findByText("Storage settings saved")
    expect(puts()[0]?.body).toEqual({
      expected_revision: 1,
      expected_cache_revision: 0,
      vector: { engine: "qdrant", deployment_mode: "cloud", endpoint_url: "http://qdrant:6333", collection_name: "team_cache", tls_verify: false, timeout_seconds: 5, api_key: "qdrant-key" },
    })
  })

  it("defers Qdrant endpoint validation until blur/save and shows the local private-endpoint hint", async () => {
    const { user } = setup(fixture({ vector: { engine: "sqlite", endpoint_url: null } }))
    await screen.findByRole("heading", { name: "Storage" })
    await openTab(user, "Vector storage")
    await user.click(screen.getByRole("radio", { name: /^Qdrant/ }))
    expect(screen.getByLabelText("Endpoint URL")).not.toHaveAttribute("aria-invalid", "true")
    expect(screen.getByText(/POLYWEB_ALLOW_PRIVATE_ENDPOINTS=true/)).toBeInTheDocument()
    await user.click(screen.getByLabelText("Endpoint URL"))
    await user.tab()
    expect(screen.getByLabelText("Endpoint URL")).toHaveAttribute("aria-invalid", "true")
  })

  it("explains the fingerprint suffix when the server does not report an active collection", async () => {
    const { user } = setup(fixture({ vector: { effective_collection_name: null } }))
    await screen.findByRole("heading", { name: "Storage" })
    await openTab(user, "Vector storage")
    expect(screen.getByText("Suffixed automatically with the active embedding fingerprint")).toBeInTheDocument()
    expect(screen.queryByText(/^Effective collection:/)).toBeNull()
    await user.type(screen.getByLabelText("Collection name"), "_v2")
    expect(screen.getByText("Suffixed automatically with the active embedding fingerprint")).toBeInTheDocument()
  })

  it("reloads the composed cache policy on Refresh and a saved vector store, never on a SQL or OTel save", async () => {
    let revision = 1
    const { user, stub } = setup(fixture(), (req) => (req.method === "PUT" ? ok(fixture({ revision: ++revision })) : undefined))
    await screen.findByRole("heading", { name: "Storage" })
    const saveWith = async (label: string, value: string) => {
      const field = screen.getByLabelText(label)
      await user.clear(field)
      await user.type(field, value)
      await user.click(within(saveBar()).getByRole("button", { name: "Save changes" }))
      await waitFor(() => expect(screen.queryByRole("region", { name: "Unsaved changes" })).toBeNull())
    }

    await saveWith("Pool size", "20")
    expect(slotToken()).toBe("0")
    await openTab(user, "Logs & traces")
    await saveWith("Retention (days)", "60")
    expect(slotToken()).toBe("0")
    await openTab(user, "Vector storage")
    await saveWith("Timeout (s)", "10")
    expect(slotToken()).toBe("1")

    const gets = stub.requestsTo(CONFIG).filter((r) => r.method === "GET").length
    await user.click(screen.getByRole("button", { name: "Refresh" }))
    expect(slotToken()).toBe("2")
    await waitFor(() => expect(stub.requestsTo(CONFIG).filter((r) => r.method === "GET").length).toBeGreaterThan(gets))
  })

  it("defers OTLP endpoint validation, hides Retention for External OTLP, masks auth headers, and clears the stored key on save", async () => {
    const { user, puts, probes } = setup(fixture(), (req) => {
      if (req.url === PROBE) return ok({ ok: true, pillar: "otel", latency_ms: 4, error: null, tested_at: "2026-12-18T10:00:00Z", details: { mode: "otlp", protocol: "otlp_http", local_store_ok: true, otlp_reachable: true, http_status: 200 } })
      return req.method === "PUT" ? ok(fixture({ revision: 2, otel: { mode: "otlp", endpoint_url: "https://otlp.example.com", api_key_configured: false } })) : undefined
    })
    await screen.findByRole("heading", { name: "Storage" })
    await openTab(user, "Logs & traces")
    expect(screen.queryByLabelText("Collector endpoint")).toBeNull()
    expect(screen.getByLabelText("Retention (days)")).toBeInTheDocument()

    await user.click(screen.getByRole("radio", { name: /^External OTLP/ }))
    expect(screen.queryByLabelText("Retention (days)")).toBeNull()
    expect(screen.getByLabelText("Collector endpoint")).not.toHaveAttribute("aria-invalid", "true")
    expect(screen.getByText(/POLYWEB_ALLOW_PRIVATE_ENDPOINTS=true/)).toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Test export" }))
    expect(await screen.findByText("Fix the highlighted fields before testing")).toBeInTheDocument()
    expect(screen.getByText("Enter the endpoint URL")).toBeInTheDocument()
    expect(probes()).toHaveLength(0)

    const headers = screen.getByLabelText("Auth headers")
    expect(headers).toHaveAttribute("type", "password")
    await user.type(screen.getByLabelText("Collector endpoint"), "https://otlp.example.com")
    await user.type(headers, "x-team: abc")
    await user.click(screen.getByRole("checkbox", { name: "Clear stored key on save" }))
    expect(screen.getByText("Will clear on save")).toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Test export" }))
    expect(await screen.findByText("Accepted export")).toBeInTheDocument()
    expect(screen.queryByText("Local trace store")).toBeNull()

    const otel = { mode: "otlp", deployment_mode: "local", endpoint_url: "https://otlp.example.com", protocol: "otlp_http", sampling_ratio: 1, default_trace_capture: "full", batch_export_interval_ms: 5000, clear_api_key: true, auth_headers: "x-team: abc" }
    expect(probes()[0]?.body).toEqual({ pillar: "otel", otel })
    await user.click(within(saveBar()).getByRole("button", { name: "Save changes" }))
    await screen.findByText("Storage settings saved")
    expect(puts()[0]?.body).toEqual({ expected_revision: 1, otel })
  })

  it("brings a hidden tab with a broken field forward when saving", async () => {
    const { user, puts } = setup(fixture())
    await screen.findByRole("heading", { name: "Storage" })
    await openTab(user, "Vector storage")
    const timeout = screen.getByLabelText("Timeout (s)")
    await user.clear(timeout)
    await user.type(timeout, "500")
    await openTab(user, "SQL database")
    await user.click(within(saveBar()).getByRole("button", { name: "Save changes" }))
    expect(screen.getByRole("tab", { name: "Vector storage" })).toHaveAttribute("aria-selected", "true")
    expect(screen.getByText("Enter a number from 0.5 to 120")).toBeInTheDocument()
    expect(puts()).toHaveLength(0)
  })

  it("shows a revision conflict and reloads fresh settings, dropping the draft", async () => {
    let gets = 0
    const { user, stub } = setup(fixture(), (req) => {
      if (req.method === "PUT") return err(409, { detail: { code: "SETTINGS_CONFLICT", message: "revision changed" } })
      if (req.url === CONFIG) { gets += 1; return ok(gets > 1 ? fixture({ revision: 9, sql: { pool_size: 25 } }) : fixture()) }
      return undefined
    })
    await screen.findByRole("heading", { name: "Storage" })
    const pool = screen.getByLabelText("Pool size")
    await user.clear(pool)
    await user.type(pool, "40")
    await user.click(within(saveBar()).getByRole("button", { name: "Save changes" }))
    expect(await screen.findByText("Storage settings changed since you opened this page")).toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "Reload settings" }))
    await waitFor(() => expect(screen.getByLabelText("Pool size")).toHaveValue(25))
    expect(stub.requestsTo(CONFIG).filter((r) => r.method === "GET").length).toBeGreaterThanOrEqual(2)
    expect(screen.queryByText("Storage settings changed since you opened this page")).toBeNull()
    expect(screen.queryByRole("region", { name: "Unsaved changes" })).toBeNull()
  })

  it("offers a retry when the settings cannot load", async () => {
    let calls = 0
    const { user } = setup(fixture(), (req) => { if (req.url === CONFIG) { calls += 1; return calls === 1 ? err(503, { detail: "down" }) : ok(fixture()) } return undefined })
    await user.click(await screen.findByRole("button", { name: "Retry" }))
    expect(await screen.findByRole("radio", { name: /^Embedded SQLite/ })).toBeChecked()
  })

  it("explains where cache settings moved after the /system/cache redirect, links Models, and dismisses cleanly", async () => {
    const { user } = setup(fixture(), undefined, "/system/storage?migrated=cache")
    const notice = await screen.findByRole("status", { name: "Cache settings moved" })
    expect(notice).toHaveTextContent("Vector store, retrieval policy, and capacity now live here in Storage")
    expect(notice).toHaveTextContent("embedding, reranker, and volatility classifier models, plus the query tester, live in Models")
    expect(within(notice).getByRole("link", { name: "Models" })).toHaveAttribute("href", "/system/models")
    await user.click(within(notice).getByRole("button", { name: "Dismiss notice" }))
    expect(screen.queryByRole("status", { name: "Cache settings moved" })).toBeNull()
    expect(screen.getByTestId("location")).toHaveTextContent(/^\/system\/storage$/)
  })

  it("redirects an administrator from /system/cache to Storage with the retrieval policy and its prerequisites", async () => {
    installImmediateLocks()
    installFakeChannel()
    installAuthStub(
      { account: adminAccountFixture() },
      (req) => answerWorkspaceAccess(req) ?? (req.url === CONFIG ? ok(fixture()) : undefined) ?? (req.url === CACHE_CONFIG ? ok(systemCacheConfigFixture()) : err(404, { detail: "unexpected" }))
    )
    render(<MemoryRouter initialEntries={["/system/cache"]}><App /><LocationProbe /></MemoryRouter>)
    await waitFor(() => expect(screen.getByTestId("location")).toHaveTextContent("/system/storage?migrated=cache"))
    expect(await screen.findByRole("status", { name: "Cache settings moved" })).toBeInTheDocument()
    const policy = await screen.findByRole("region", { name: "Cache retrieval policy" })
    expect(await within(policy).findByText("Qdrant configured")).toBeInTheDocument()
    expect(within(policy).getByRole("link", { name: /^Embedding model: Configured/ })).toHaveAttribute("href", "/system/models")
    const nav = screen.getByRole("navigation", { name: "Settings" })
    expect(within(nav).queryByRole("link", { name: "Cache", exact: true })).toBeNull()
    expect(within(nav).getByRole("link", { name: "Models", exact: true })).toHaveAttribute("href", "/system/models")
  })

  it("keeps an unsaved cache policy edit across a SQL save and reloads it with the page Refresh", async () => {
    installImmediateLocks()
    installFakeChannel()
    let cacheGets = 0
    installAuthStub({ account: adminAccountFixture() }, (req) => {
      const access = answerWorkspaceAccess(req)
      if (access) return access
      if (req.url === CONFIG) return ok(fixture({ revision: req.method === "PUT" ? 2 : 1 }))
      if (req.url === CACHE_CONFIG && req.method === "GET") { cacheGets += 1; return ok(systemCacheConfigFixture()) }
      return err(404, { detail: "unexpected" })
    })
    const user = userEvent.setup()
    render(<MemoryRouter initialEntries={["/system/storage"]}><App /></MemoryRouter>)
    await user.click(await screen.findByRole("combobox", { name: "Retrieval strategy" }))
    await user.click(screen.getByRole("option", { name: /^Keyword/ }))
    const cachePending = () => screen.queryByRole("region", { name: "Unsaved cache policy changes" })
    expect(cachePending()).toHaveTextContent("1 unsaved change")
    const loadedGets = cacheGets

    const pool = screen.getByLabelText("Pool size")
    await user.clear(pool)
    await user.type(pool, "20")
    await user.click(within(saveBar()).getByRole("button", { name: "Save changes" }))
    await screen.findByText("Storage settings saved")
    expect(cachePending()).toHaveTextContent("1 unsaved change")
    expect(screen.getByRole("combobox", { name: "Retrieval strategy" })).toHaveTextContent("Keyword (BM25)")
    expect(cacheGets).toBe(loadedGets)

    await user.click(screen.getByRole("button", { name: "Refresh" }))
    await waitFor(() => expect(cacheGets).toBeGreaterThan(loadedGets))
    await waitFor(() => expect(cachePending()).toBeNull())
    expect(screen.getByRole("combobox", { name: "Retrieval strategy" })).toHaveTextContent("Hybrid")
  })

  it("redirects a member away from /system/storage without calling the storage endpoint", async () => {
    installImmediateLocks()
    installFakeChannel()
    const stub = installAuthStub(
      { account: agentAccountFixture() },
      (req) => answerWorkspaceAccess(req, { systemPermissions: [], projects: [projectFixture()] }) ?? err(404, { detail: "unexpected" })
    )
    render(<MemoryRouter initialEntries={["/system/storage"]}><App /><LocationProbe /></MemoryRouter>)
    await waitFor(() => expect(screen.getByTestId("location")).toHaveTextContent("/projects"))
    expect(screen.queryByRole("link", { name: "Storage" })).toBeNull()
    expect(stub.requestsTo(CONFIG)).toHaveLength(0)
  })
})
