import { afterEach, describe, expect, it, vi } from "vitest"
import { render, screen, waitFor, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { MemoryRouter, useLocation } from "react-router"
import App from "@/App"
import type { CacheSystemConfigResponse } from "@/domains/cache"
import { SystemCachePage } from "@/features/system-cache"
import { answerWorkspaceAccess, projectFixture } from "@/test/accessFixtures"
import { agentAccountFixture } from "@/test/authFixtures"
import { installFakeChannel, installImmediateLocks, removeLocks } from "@/test/browserStubs"
import { deferred, err, installAuthStub, installFetchStub, ok } from "@/test/fetchMock"

function configFixture(overrides?: Partial<CacheSystemConfigResponse>): CacheSystemConfigResponse {
  return {
    revision: 1,
    config: {
      backend: "qdrant", qdrant_url: "http://qdrant:6333", qdrant_collection: "polyweb_semantic_cache", retrieval_mode: "hybrid",
      embedding_backend: "tei", embedding_base_url: "http://tei-embed:8080", embedding_model: "jinaai/jina-embeddings-v2-small-en", embedding_dimensions: 512,
      rerank_backend: "tei", rerank_base_url: "http://tei-rerank:8081", rerank_model: "BAAI/bge-reranker-v2-m3",
      classifier_backend: "systemone_http", classifier_base_url: "https://openrouter.ai", classifier_model: "typesafe/jev-1.14",
      vault_revision: 1, lookup_timeout_ms: 500, max_cache_bytes: 536_870_912, max_entries: 50_000, cleanup_interval_seconds: 300,
    },
    embedding_fingerprint: "jina:512",
    effective_qdrant_collection: null,
    secrets: { qdrant_configured: true, embedding_configured: true, rerank_configured: true, classifier_configured: true },
    namespace_reset_notice: false,
    allow_private_endpoints: false,
    ...overrides,
  }
}

function LocationProbe() {
  return <div data-testid="location">{useLocation().pathname}</div>
}

afterEach(() => {
  removeLocks()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe("SystemCachePage", () => {
  it("saves retrieval strategy and capacity changes via SettingsSaveBar and handles 409 reload", async () => {
    const user = userEvent.setup()
    let current = configFixture()
    let putStep = 0
    const stub = installFetchStub((req) => {
      if (req.url === "/api/v1/system/cache/config" && req.method === "GET") return ok(current)
      if (req.url === "/api/v1/system/cache/config" && req.method === "PUT") {
        putStep += 1
        if (putStep === 1) {
          current = configFixture({ revision: 2 })
          return err(409, { detail: { code: "SETTINGS_CONFLICT", message: "stale revision" } })
        }
        const body = req.body as { config: CacheSystemConfigResponse["config"] }
        current = { ...current, revision: 3, config: body.config }
        return ok(current)
      }
      return err(404, { detail: "unexpected" })
    })

    render(<SystemCachePage />)
    const strategy = await screen.findByRole("combobox", { name: "Retrieval strategy" })
    expect(strategy).toHaveTextContent("Hybrid")
    await user.click(strategy)
    await user.click(screen.getByRole("option", { name: /^Keyword/ }))
    const saveBar = screen.getByRole("region", { name: "Unsaved changes" })
    expect(saveBar).toHaveTextContent("1 unsaved change")

    await user.click(within(saveBar).getByRole("button", { name: "Save changes" }))
    expect(await screen.findByText("Cache settings changed since you opened this page")).toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Reload settings" }))
    await waitFor(() => expect(screen.queryByText("Cache settings changed since you opened this page")).toBeNull())

    await user.click(screen.getByRole("combobox", { name: "Retrieval strategy" }))
    await user.click(screen.getByRole("option", { name: /^Keyword/ }))
    await user.click(screen.getByRole("button", { name: "Save changes" }))
    await screen.findByText("Cache infrastructure saved")
    expect(stub.requestsTo("/api/v1/system/cache/config").filter((r) => r.method === "PUT").at(-1)?.body).toMatchObject({
      expected_revision: 2,
      config: { retrieval_mode: "bm25" },
    })
  })

  it("redirects member away from /system/cache cleanly without calling the cache admin endpoint", async () => {
    installImmediateLocks()
    installFakeChannel()
    const stub = installAuthStub(
      { account: agentAccountFixture() },
      (req) => answerWorkspaceAccess(req, { systemPermissions: [], projects: [projectFixture()] }) ?? err(404, { detail: "unexpected" })
    )
    render(<MemoryRouter initialEntries={["/system/cache"]}><App /><LocationProbe /></MemoryRouter>)
    await waitFor(() => expect(screen.getByTestId("location")).toHaveTextContent("/projects"))
    expect(stub.requestsTo("/api/v1/system/cache/config")).toHaveLength(0)
  })

  it("disables initial-load Retry button while refreshing and recovers once reload resolves", async () => {
    const user = userEvent.setup()
    const retryDeferred = deferred<Response>()
    let getCount = 0
    installFetchStub((req) => {
      if (req.url === "/api/v1/system/cache/config" && req.method === "GET") {
        getCount += 1
        return getCount === 1 ? err(503, { detail: "database busy" }) : retryDeferred.promise
      }
      return err(404, { detail: "unexpected" })
    })
    render(<SystemCachePage />)
    await user.click(await screen.findByRole("button", { name: "Retry" }))
    expect(screen.getByRole("button", { name: "Retry" })).toBeDisabled()
    retryDeferred.resolve(ok(configFixture()))
    await screen.findByRole("combobox", { name: "Retrieval strategy" })
  })

  it("classifies sample queries inside AdvancedSection with plain-English categories and clean error state", async () => {
    const user = userEvent.setup()
    let call = 0
    installFetchStub((req) => {
      if (req.url === "/api/v1/system/cache/config" && req.method === "GET") return ok(configFixture())
      if (req.url === "/api/v1/system/cache/systemone/classify" && req.method === "POST") {
        call += 1
        if (call === 1) return ok({ category: "semi_static", sub_category: "documentation", recommended_ttl_seconds: 3600, confidence: 0.93, source: "systemone_http", reason: "OpenRouter Jev classified semi_static/documentation (0.93)", cacheable: true, inference_ms: 24.3, cacheable_score: 0.93, model: "typesafe/jev-1.14" })
        if (call === 2) return ok({ category: "realtime", sub_category: "live_or_recency_query", recommended_ttl_seconds: 0, confidence: 0.95, source: "heuristic", reason: "Fallback to heuristic (systemone_mock unsupported): Realtime trigger.", cacheable: false, inference_ms: 0.2, cacheable_score: null, model: null })
        return err(503, { detail: "Classifier endpoint returned HTTP 503" })
      }
      return err(404, { detail: "unexpected" })
    })
    render(<SystemCachePage />)
    await screen.findByRole("heading", { name: "Cache" })
    await user.click(screen.getByRole("button", { name: "Test query volatility" }))
    const input = screen.getByLabelText("Sample query")
    await user.type(input, "python asyncio documentation")
    await user.click(screen.getByRole("button", { name: "Classify query" }))
    await screen.findByText("Semi-static")
    expect(screen.getByText("Documentation · 93% confidence")).toBeInTheDocument()
    await user.clear(input)
    await user.type(input, "btc price right now")
    await user.click(screen.getByRole("button", { name: "Classify query" }))
    await screen.findByText("Real-time")
    await user.clear(input)
    await user.type(input, "failing query")
    await user.click(screen.getByRole("button", { name: "Classify query" }))
    await screen.findByText(/Classifier endpoint returned HTTP 503/i)
  })

  it("edits capacity and timeout budgets through SettingsSaveBar and confirms cache cleanup via ConfirmDialog", async () => {
    const user = userEvent.setup()
    const base = configFixture()
    const stub = installFetchStub((req) => {
      if (req.url === "/api/v1/system/cache/config" && req.method === "GET") return ok(base)
      if (req.url === "/api/v1/system/cache/config" && req.method === "PUT") return ok({ ...base, revision: 2, config: (req.body as { config: CacheSystemConfigResponse["config"] }).config })
      if (req.url === "/api/v1/system/cache/cleanup" && req.method === "POST") {
        return ok({ expired_removed: 4, evicted_removed: 0, purged_removed: 0, vector_removed: 2, freed_bytes: 12_000, remaining_entries: 96, remaining_bytes: 400_000, ran_at: "2026-12-13T00:00:00Z" })
      }
      return err(404, { detail: "unexpected" })
    })
    render(<SystemCachePage />)
    await screen.findByRole("heading", { name: "Cache" })
    await user.click(screen.getByRole("button", { name: "Capacity, timeouts & maintenance" }))
    const timeout = screen.getByRole("spinbutton", { name: "Lookup timeout (ms)" })
    await user.clear(timeout)
    await user.type(timeout, "750")
    await user.click(screen.getByRole("button", { name: "Save changes" }))
    await screen.findByText("Cache infrastructure saved")
    await user.click(screen.getByRole("button", { name: "Sweep expired entries" }))
    const dialog = screen.getByRole("dialog", { name: "Sweep expired cache entries" })
    await user.click(within(dialog).getByRole("button", { name: "Sweep expired entries" }))
    await screen.findByText("Removed 4 expired entries")
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull())
    expect(stub.requestsTo("/api/v1/system/cache/cleanup")).toHaveLength(1)
  })
})
