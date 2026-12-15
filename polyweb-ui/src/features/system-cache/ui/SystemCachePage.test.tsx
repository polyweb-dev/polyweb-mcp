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
    ...overrides,
  }
}

function LocationProbe() {
  const { pathname } = useLocation()
  return <div data-testid="location">{pathname}</div>
}

afterEach(() => {
  removeLocks()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe("SystemCachePage", () => {
  it("uses flex vault badges, clears all 4 vault slots reliably, and keeps one SettingsSaveBar", async () => {
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {})
    const user = userEvent.setup()
    const base = configFixture()
    const stub = installFetchStub((req) => {
      if (req.url === "/api/v1/system/cache/config" && req.method === "GET") return ok(base)
      if (req.url === "/api/v1/system/cache/config" && req.method === "PUT") {
        return ok({
          ...base,
          revision: 2,
          secrets: { qdrant_configured: false, embedding_configured: false, rerank_configured: false, classifier_configured: false },
        })
      }
      return err(404, { detail: "unexpected" })
    })

    render(<SystemCachePage />)
    await screen.findByRole("heading", { name: "Cache" })
    expect(screen.queryByRole("button", { name: /save/i })).toBeNull()
    expect(screen.getByText(/dynamic, or real-time lifetimes/i)).toBeInTheDocument()

    const storedTags = screen.getAllByText("Stored in vault")
    expect(storedTags).toHaveLength(4)
    for (const tag of storedTags) {
      expect(tag.parentElement?.className).toContain("flex")
      expect(tag.parentElement?.className).toContain("min-h-5")
      expect(tag.parentElement?.className).not.toContain("absolute")
    }

    const checkboxes = screen.getAllByRole("checkbox", { name: "Clear stored key on save" })
    expect(checkboxes).toHaveLength(4)
    for (const box of checkboxes) await user.click(box)

    expect(screen.getAllByText("Will clear on save")).toHaveLength(4)
    const saveBar = screen.getByRole("region", { name: "Unsaved changes" })
    expect(saveBar).toHaveTextContent("4 unsaved changes")
    expect(screen.getAllByRole("button", { name: "Save changes" })).toHaveLength(1)

    await user.click(within(saveBar).getByRole("button", { name: "Save changes" }))
    await screen.findByText("Cache infrastructure saved")

    const putBody = stub.requestsTo("/api/v1/system/cache/config").find((r) => r.method === "PUT")?.body as Record<string, unknown>
    expect(putBody.clear_qdrant_api_key).toBe(true)
    expect(putBody.clear_embedding_api_key).toBe(true)
    expect(putBody.clear_rerank_api_key).toBe(true)
    expect(putBody.clear_classifier_api_key).toBe(true)
    expect(putBody.qdrant_api_key).toBeUndefined()
    expect(putBody.embedding_api_key).toBeUndefined()
    expect(consoleError).not.toHaveBeenCalled()
  })

  it("resets DOM inputs and validation alerts on same-revision Refresh and keeps single-label spinbuttons", async () => {
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {})
    const user = userEvent.setup()
    const base = configFixture()
    let getCount = 0
    const stub = installFetchStub((req) => {
      if (req.url === "/api/v1/system/cache/config" && req.method === "GET") {
        getCount += 1
        return ok(base)
      }
      return err(404, { detail: "unexpected" })
    })

    render(<SystemCachePage />)
    const dims = (await screen.findByRole("spinbutton", { name: "Dimensions" })) as HTMLInputElement
    expect(screen.getByRole("combobox", { name: "Vector store" })).toHaveTextContent("Qdrant")
    expect(screen.getByRole("combobox", { name: "Vector store" })).not.toHaveTextContent("External vector database")

    await user.clear(dims)
    await user.type(dims, "9999")
    const collection = screen.getByLabelText("Collection name") as HTMLInputElement
    await user.clear(collection)
    await user.type(collection, "bad..name")

    await user.click(screen.getByRole("button", { name: "Save changes" }))
    expect(screen.getByText("Fix the highlighted fields before saving")).toBeInTheDocument()
    expect(stub.requests.filter((r) => r.method === "PUT")).toHaveLength(0)

    await user.click(screen.getByRole("button", { name: "Refresh" }))
    await waitFor(() => expect(getCount).toBe(2))
    expect((screen.getByRole("spinbutton", { name: "Dimensions" }) as HTMLInputElement).value).toBe("512")
    expect((screen.getByLabelText("Collection name") as HTMLInputElement).value).toBe("polyweb_semantic_cache")
    expect(screen.queryByText("Fix the highlighted fields before saving")).toBeNull()
    expect(screen.queryByRole("region", { name: "Unsaved changes" })).toBeNull()
    expect(consoleError).not.toHaveBeenCalled()
  })

  it("shows the fingerprint-scoped Qdrant collection in use and falls back to a hint while the name is edited", async () => {
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {})
    const user = userEvent.setup()
    installFetchStub((req) =>
      req.url === "/api/v1/system/cache/config" && req.method === "GET"
        ? ok(configFixture({ effective_qdrant_collection: "polyweb_semantic_cache_a1b2c3d4e5f60718" }))
        : err(404, { detail: "unexpected" })
    )
    render(<SystemCachePage />)
    const collection = (await screen.findByLabelText("Collection name")) as HTMLInputElement
    expect(collection).toHaveAccessibleDescription("Active collection: polyweb_semantic_cache_a1b2c3d4e5f60718")
    expect(screen.getByText("polyweb_semantic_cache_a1b2c3d4e5f60718")).toHaveClass("font-mono")

    await user.type(collection, "_v2")
    expect(collection).toHaveAccessibleDescription("Suffixed automatically with the active embedding fingerprint")
    expect(screen.queryByText("polyweb_semantic_cache_a1b2c3d4e5f60718")).toBeNull()
    await user.click(screen.getByRole("button", { name: "Discard" }))
    expect(screen.getByLabelText("Collection name")).toHaveAccessibleDescription("Active collection: polyweb_semantic_cache_a1b2c3d4e5f60718")
    expect(consoleError).not.toHaveBeenCalled()
  })

  it("explains the fingerprint suffix when the server does not report an active collection", async () => {
    installFetchStub((req) => (req.url === "/api/v1/system/cache/config" ? ok(configFixture()) : err(404, { detail: "unexpected" })))
    render(<SystemCachePage />)
    expect(await screen.findByLabelText("Collection name")).toHaveAccessibleDescription("Suffixed automatically with the active embedding fingerprint")
  })

  it("handles 422 sentence-casing, 409 conflict recovery with Reload settings, namespace warning, and secret rotation without leaking secrets", async () => {
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {})
    const user = userEvent.setup()
    let current = configFixture()
    let putStep = 0
    const stub = installFetchStub((req) => {
      if (req.url === "/api/v1/system/cache/config" && req.method === "GET") return ok(current)
      if (req.url === "/api/v1/system/cache/config" && req.method === "PUT") {
        putStep += 1
        if (putStep === 1) return err(422, { detail: "private or local hosts are not allowed for cache endpoints" })
        if (putStep === 2) {
          current = configFixture({ revision: 2 })
          return err(409, { detail: { code: "SETTINGS_CONFLICT", message: "stale revision" } })
        }
        return ok({ ...current, revision: 3, namespace_reset_notice: true })
      }
      return err(404, { detail: "unexpected" })
    })

    render(<SystemCachePage />)
    const modelInput = (await screen.findByLabelText("Model ID", { selector: "#cache-embedding-model" })) as HTMLInputElement
    await user.clear(modelInput)
    await user.type(modelInput, "BAAI/bge-small-en-v1.5")
    expect(screen.getByText(/isolates a fresh vector namespace/i)).toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "Save changes" }))
    const errAlert = await screen.findByText("Private or local hosts are not allowed for cache endpoints")
    expect(errAlert).toHaveClass("scroll-mt-4")
    await user.click(screen.getByRole("button", { name: "Save changes" }))
    const conflictAlert = await screen.findByText("Cache settings changed since you opened this page")
    expect(conflictAlert.closest('[role="alert"]')).toHaveClass("scroll-mt-4")
    await user.click(screen.getByRole("button", { name: "Reload settings" }))
    await waitFor(() => expect(screen.queryByText("Cache settings changed since you opened this page")).toBeNull())

    const keyInput = screen.getByLabelText("Embedding API key") as HTMLInputElement
    await user.type(keyInput, "sk-rotated-vault-secret")
    await user.click(screen.getByRole("button", { name: "Save changes" }))
    await screen.findByText(/new vector namespace is active/i)
    const lastPut = stub.requestsTo("/api/v1/system/cache/config").filter((r) => r.method === "PUT").at(-1)?.body as Record<string, unknown>
    expect(lastPut.expected_revision).toBe(2)
    expect(lastPut.embedding_api_key).toBe("sk-rotated-vault-secret")
    expect(lastPut.clear_embedding_api_key).toBe(false)
    expect((screen.getByLabelText("Embedding API key") as HTMLInputElement).value).toBe("")
    expect(document.body.textContent).not.toContain("sk-rotated-vault-secret")
    expect(consoleError).not.toHaveBeenCalled()
  })

  it("redirects member away from /system/cache cleanly without calling the cache admin endpoint", async () => {
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {})
    installImmediateLocks()
    installFakeChannel()
    const stub = installAuthStub(
      { account: agentAccountFixture() },
      (req) => answerWorkspaceAccess(req, { systemPermissions: [], projects: [projectFixture()] }) ?? err(404, { detail: "unexpected" })
    )

    render(
      <MemoryRouter initialEntries={["/system/cache"]}>
        <App />
        <LocationProbe />
      </MemoryRouter>
    )

    await waitFor(() => expect(screen.getByTestId("location")).toHaveTextContent("/projects"))
    expect(within(screen.getByRole("navigation", { name: "Primary" })).queryByRole("link", { name: "Cache" })).toBeNull()
    expect(stub.requestsTo("/api/v1/system/cache/config")).toHaveLength(0)
    expect(consoleError).not.toHaveBeenCalled()
  })

  it("switches Select backends, falls back hidden invalid URLs, skips namespace warning on disable, and clears dirty secrets on Refresh", async () => {
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {})
    const user = userEvent.setup()
    let current = configFixture()
    let getCount = 0
    const stub = installFetchStub((req) => {
      if (req.url === "/api/v1/system/cache/config" && req.method === "GET") { getCount += 1; return ok(current) }
      if (req.url === "/api/v1/system/cache/config" && req.method === "PUT") {
        const body = req.body as { config: CacheSystemConfigResponse["config"] }
        current = { ...current, revision: 2, config: body.config }
        return ok(current)
      }
      return err(404, { detail: "unexpected" })
    })

    render(<SystemCachePage />)
    const qdrantUrl = await screen.findByLabelText("Qdrant URL")
    await user.clear(qdrantUrl)
    await user.type(qdrantUrl, "bad url")
    expect(screen.getByText(/Enter a valid http or https URL/i)).toBeInTheDocument()

    await user.click(screen.getByRole("combobox", { name: "Vector store" }))
    await user.click(screen.getByRole("option", { name: /^SQLite/ }))
    await user.click(screen.getByRole("combobox", { name: "Embedding provider" }))
    await user.click(screen.getByRole("option", { name: "Disabled" }))
    expect(screen.queryByText(/isolates a fresh vector namespace/i)).toBeNull()

    await user.click(screen.getByRole("button", { name: "Save changes" }))
    await screen.findByText("Cache infrastructure saved")
    const putBody = stub.requestsTo("/api/v1/system/cache/config").find((r) => r.method === "PUT")?.body as { config: Record<string, unknown> }
    expect(putBody.config.backend).toBe("sqlite")
    expect(putBody.config.qdrant_url).toBe("http://qdrant:6333")
    expect(putBody.config.embedding_backend).toBe("none")

    const rerankKey = screen.getByLabelText("Reranker API key") as HTMLInputElement
    const classifierBox = within(screen.getByRole("region", { name: "Volatility classifier" })).getByRole("checkbox", { name: "Clear stored key on save" })
    await user.type(rerankKey, "sk-temp-dirty")
    await user.click(classifierBox)
    await user.click(screen.getByRole("button", { name: "Refresh" }))
    await waitFor(() => expect(getCount).toBe(2))
    expect((screen.getByLabelText("Reranker API key") as HTMLInputElement).value).toBe("")
    expect(within(screen.getByRole("region", { name: "Volatility classifier" })).getByRole("checkbox", { name: "Clear stored key on save" })).not.toBeChecked()
    expect(consoleError).not.toHaveBeenCalled()
  })

  it("runs independent connection probes with non-duplicated dimensions, error badges, and Refresh stale-guard", async () => {
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {})
    const user = userEvent.setup()
    const embedDeferred = deferred<Response>(), qdrantDeferred = deferred<Response>()
    let getCount = 0
    const stub = installFetchStub((req) => {
      if (req.url === "/api/v1/system/cache/config" && req.method === "GET") { getCount += 1; return ok(configFixture()) }
      if (req.url === "/api/v1/system/cache/test-connection" && req.method === "POST") {
        const body = req.body as { target?: string }
        if (body.target === "embedding") return embedDeferred.promise
        if (body.target === "vector_store") return qdrantDeferred.promise
        if (body.target === "classifier") return ok({ target: "classifier", ok: false, latency_ms: 12, detail: "Classifier API key is required for systemone_http", detected_dimensions: null, configured_dimensions: null, dimension_mismatch: false, tested_at: "2026-12-13T00:00:00Z" })
        return ok({ target: "rerank", ok: false, latency_ms: 42, detail: "Reranker returned HTTP 503.", detected_dimensions: null, configured_dimensions: null, dimension_mismatch: false, tested_at: "2026-12-13T00:00:00Z" })
      }
      return err(404, { detail: "unexpected" })
    })

    render(<SystemCachePage />)
    await screen.findByRole("heading", { name: "Cache" })
    await user.type(screen.getByLabelText("Embedding API key"), "sk-draft-embed")
    const embedSection = screen.getByRole("region", { name: "Embedding model" })
    const rerankSection = screen.getByRole("region", { name: "Reranker model" })
    const classifierSection = screen.getByRole("region", { name: "Volatility classifier" })
    await user.click(within(embedSection).getByRole("button", { name: "Test connection" }))
    expect(within(embedSection).getByRole("button", { name: "Test connection" })).toBeDisabled()
    expect(within(embedSection).getByText("Testing…")).toBeInTheDocument()
    expect(within(rerankSection).getByRole("button", { name: "Test connection" })).toBeEnabled()

    await user.click(within(rerankSection).getByRole("button", { name: "Test connection" }))
    await within(rerankSection).findByText("Failed")
    expect(within(rerankSection).getByText("Reranker returned HTTP 503")).toBeInTheDocument()
    await user.click(within(classifierSection).getByRole("button", { name: "Test connection" }))
    await within(classifierSection).findByText("Classifier API key is required for SystemOne HTTP")
    expect(classifierSection.textContent).not.toContain("systemone_http")

    embedDeferred.resolve(ok({ target: "embedding", ok: true, latency_ms: 18.4, detail: "Embedding adapter ready (512d)", detected_dimensions: 512, configured_dimensions: 512, dimension_mismatch: false, tested_at: "2026-12-13T00:00:00Z" }))
    await within(embedSection).findByText("Reachable")
    const embedProbeStatus = within(embedSection).getByRole("status")
    expect(embedProbeStatus).not.toHaveAttribute("title")
    expect(embedProbeStatus).toHaveTextContent("Reachable, 18 ms, 512d")
    expect(within(embedSection).getByText("18 ms")).toBeInTheDocument()
    expect(embedSection.textContent?.match(/512d/g) ?? []).toHaveLength(1)
    expect(stub.requestsTo("/api/v1/system/cache/test-connection")[0]?.body).toMatchObject({ target: "embedding", embedding_api_key: "sk-draft-embed", embedding_dimensions: 512 })
    await user.type(within(embedSection).getByLabelText("Model ID"), "-v2")
    expect(within(embedSection).queryByText("Reachable")).toBeNull()
    expect(within(rerankSection).getByText("Failed")).toBeInTheDocument()

    await user.click(within(screen.getByRole("region", { name: "Vector storage" })).getByRole("button", { name: "Test connection" }))
    await user.click(screen.getByRole("button", { name: "Refresh" }))
    await waitFor(() => expect(getCount).toBe(2))
    qdrantDeferred.resolve(ok({ target: "vector_store", ok: true, latency_ms: 9, detail: "Qdrant ready", detected_dimensions: null, configured_dimensions: null, dimension_mismatch: false, tested_at: "2026-12-13T00:00:00Z" }))
    await new Promise((resolve) => setTimeout(resolve, 0))
    expect(within(screen.getByRole("region", { name: "Vector storage" })).queryByText("Reachable")).toBeNull()
    expect(within(screen.getByRole("region", { name: "Reranker model" })).queryByText("Failed")).toBeNull()
    expect(consoleError).not.toHaveBeenCalled()
  })

  it("classifies sample queries inside AdvancedSection with plain-English categories and clean error state", async () => {
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {})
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
    expect(screen.queryByLabelText("Sample query")).toBeNull()
    await user.click(screen.getByRole("button", { name: "Test query volatility" }))
    const input = screen.getByLabelText("Sample query")
    await user.type(input, "python asyncio documentation")
    await user.click(screen.getByRole("button", { name: "Classify query" }))
    await screen.findByText("Semi-static")
    const summaryEl = screen.getByText("Documentation · 93% confidence")
    expect(summaryEl).toBeInTheDocument()
    expect(summaryEl.textContent).not.toContain("Semi-static")
    expect(summaryEl.closest('[role="status"]')?.textContent).not.toMatch(/[a-z]+_[a-z]+/)
    expect(screen.getByText("1h")).toBeInTheDocument()
    expect(screen.getByText("typesafe/jev-1.14")).toBeInTheDocument()
    expect(screen.getByText("24 ms")).toBeInTheDocument()
    expect(document.body.textContent).not.toContain("OpenRouter Jev")
    expect(document.body.textContent).not.toContain("semi_static")
    expect(document.body.textContent).not.toContain("systemone_http")

    await user.clear(input)
    await user.type(input, "btc price right now")
    await user.click(screen.getByRole("button", { name: "Classify query" }))
    await screen.findByText("Real-time")
    expect(screen.getByText("Fallback to heuristic (SystemOne Mock unsupported): Real-time trigger")).toBeInTheDocument()
    expect(document.body.textContent).not.toContain("systemone_mock")
    expect(screen.getByText("No cache")).toBeInTheDocument()
    expect(screen.getByText("< 1 ms")).toBeInTheDocument()

    await user.clear(input)
    await user.type(input, "failing query")
    await user.click(screen.getByRole("button", { name: "Classify query" }))
    await screen.findByText(/Classifier endpoint returned HTTP 503/i)
    expect(consoleError).not.toHaveBeenCalled()
  })

  it("edits capacity and timeout budgets through SettingsSaveBar and confirms cache cleanup via ConfirmDialog", async () => {
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {})
    const user = userEvent.setup()
    const base = configFixture()
    const stub = installFetchStub((req) => {
      if (req.url === "/api/v1/system/cache/config" && req.method === "GET") return ok(base)
      if (req.url === "/api/v1/system/cache/config" && req.method === "PUT") {
        const body = req.body as { config: CacheSystemConfigResponse["config"] }
        return ok({ ...base, revision: 2, config: body.config })
      }
      if (req.url === "/api/v1/system/cache/cleanup" && req.method === "POST") {
        return ok({ expired_removed: 4, evicted_removed: 0, purged_removed: 0, vector_removed: 2, freed_bytes: 12_000, remaining_entries: 96, remaining_bytes: 400_000, ran_at: "2026-12-13T00:00:00Z" })
      }
      return err(404, { detail: "unexpected" })
    })

    render(<SystemCachePage />)
    await screen.findByRole("heading", { name: "Cache" })
    expect(screen.queryByRole("spinbutton", { name: "Lookup timeout (ms)" })).toBeNull()
    await user.click(screen.getByRole("button", { name: "Capacity, timeouts & maintenance" }))

    const timeout = screen.getByRole("spinbutton", { name: "Lookup timeout (ms)" }) as HTMLInputElement
    const maxSize = screen.getByRole("spinbutton", { name: "Max cache size (MB)" }) as HTMLInputElement
    expect(screen.getByRole("spinbutton", { name: "Max cached entries" })).toBeInTheDocument()
    expect(screen.getByRole("spinbutton", { name: "Cleanup interval (s)" })).toBeInTheDocument()
    await user.clear(timeout)
    await user.type(timeout, "750")
    await user.clear(maxSize)
    await user.type(maxSize, "1024")
    const saveBar = screen.getByRole("region", { name: "Unsaved changes" })
    expect(saveBar).toHaveTextContent("2 unsaved changes")
    await user.click(within(saveBar).getByRole("button", { name: "Save changes" }))
    await screen.findByText("Cache infrastructure saved")
    const putBody = stub.requestsTo("/api/v1/system/cache/config").find((r) => r.method === "PUT")?.body as { config: Record<string, unknown> }
    expect(putBody.config.lookup_timeout_ms).toBe(750)
    expect(putBody.config.max_cache_bytes).toBe(1024 * 1_048_576)

    await user.click(screen.getByRole("button", { name: "Sweep expired entries" }))
    const dialog = screen.getByRole("dialog", { name: "Sweep expired cache entries" })
    await user.click(within(dialog).getByRole("button", { name: "Sweep expired entries" }))
    await screen.findByText("Removed 4 expired entries")
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull())
    expect(stub.requestsTo("/api/v1/system/cache/cleanup")).toHaveLength(1)
    expect(consoleError).not.toHaveBeenCalled()
  })

  it("applies optional SystemOne presets, reads manual edits as Custom, and saves a keyless local endpoint", async () => {
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {})
    const user = userEvent.setup()
    const base = configFixture({ secrets: { qdrant_configured: true, embedding_configured: true, rerank_configured: true, classifier_configured: false } })
    const stub = installFetchStub((req) => {
      if (req.url === "/api/v1/system/cache/config" && req.method === "GET") return ok(base)
      if (req.url === "/api/v1/system/cache/config" && req.method === "PUT") {
        const body = req.body as { config: CacheSystemConfigResponse["config"] }
        return ok({ ...base, revision: 2, config: body.config })
      }
      return err(404, { detail: "unexpected" })
    })

    render(<SystemCachePage />)
    const section = await screen.findByRole("region", { name: "Volatility classifier" })
    const preset = within(section).getByRole("combobox", { name: "Preset" })
    const url = within(section).getByLabelText("Endpoint URL") as HTMLInputElement
    const model = within(section).getByLabelText("Model ID") as HTMLInputElement
    expect(preset).toHaveTextContent("OpenRouter — TypeSafe Jev 1.14")
    expect(within(section).getByLabelText("Classifier API key")).toHaveAccessibleDescription(/Required for OpenRouter/)

    await user.click(preset)
    await user.click(screen.getByRole("option", { name: /TypeSafe Jev Latest/ }))
    expect(model.value).toBe("~typesafe/jev-latest")
    expect(url.value).toBe("https://openrouter.ai")
    expect(screen.getByRole("region", { name: "Unsaved changes" })).toHaveTextContent("1 unsaved change")

    await user.type(model, "-beta")
    expect(preset).toHaveTextContent("Custom")
    expect(model.value).toBe("~typesafe/jev-latest-beta")
    await user.click(preset)
    await user.click(screen.getByRole("option", { name: /Local SystemOne HTTP/ }))
    expect(preset).toHaveTextContent("Local SystemOne HTTP")
    await user.type(url, "/")
    expect(preset).toHaveTextContent("Local SystemOne HTTP")
    await user.type(url, "v1")
    expect(preset).toHaveTextContent("Custom")
    await user.clear(url)
    await user.type(url, "http://localhost:8090")
    expect(preset).toHaveTextContent("Local SystemOne HTTP")

    await user.click(screen.getByRole("button", { name: "Save changes" }))
    await screen.findByText("Cache infrastructure saved")
    const putBody = stub.requestsTo("/api/v1/system/cache/config").find((r) => r.method === "PUT")?.body as { config: Record<string, unknown> } & Record<string, unknown>
    expect(putBody.config).toMatchObject({ classifier_backend: "systemone_http", classifier_base_url: "http://localhost:8090", classifier_model: "typesafe/jev-1.14" })
    expect(putBody.classifier_api_key).toBeUndefined()
    expect(putBody.clear_classifier_api_key).toBe(false)
    expect(consoleError).not.toHaveBeenCalled()
  })

  it("applies the OpenRouter BGE-M3 512d embedding preset over a stale dimensions draft and reads edits as Custom", async () => {
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {})
    const user = userEvent.setup()
    const base = configFixture()
    const stub = installFetchStub((req) => {
      if (req.url === "/api/v1/system/cache/config" && req.method === "GET") return ok(base)
      if (req.url === "/api/v1/system/cache/config" && req.method === "PUT") return ok({ ...base, revision: 2, config: (req.body as { config: CacheSystemConfigResponse["config"] }).config })
      return err(404, { detail: "unexpected" })
    })

    render(<SystemCachePage />)
    const section = await screen.findByRole("region", { name: "Embedding model" })
    const preset = within(section).getByRole("combobox", { name: "Preset" })
    const dims = within(section).getByRole("spinbutton", { name: "Dimensions" }) as HTMLInputElement
    expect(preset).toHaveTextContent("Custom")
    await user.clear(dims)
    await user.type(dims, "9")
    expect(within(section).getByRole("alert")).toHaveTextContent(/whole number from 64/)

    await user.click(preset)
    await user.click(screen.getByRole("option", { name: /BGE-M3 \(512d MRL\)/ }))
    const url = within(section).getByLabelText("Endpoint URL") as HTMLInputElement
    const model = within(section).getByLabelText("Model ID") as HTMLInputElement
    expect(preset).toHaveTextContent("OpenRouter — BGE-M3 (512d MRL)")
    expect(within(section).getByRole("combobox", { name: "Embedding provider" })).toHaveTextContent("OpenAI-compatible")
    expect([url.value, model.value, dims.value]).toEqual(["https://openrouter.ai/api/v1", "baai/bge-m3", "512"])
    expect(within(section).queryByRole("alert")).toBeNull()
    expect(within(section).getByLabelText("Embedding API key")).toHaveAccessibleDescription(/Required for OpenRouter and OpenAI/)

    await user.clear(dims)
    await user.type(dims, "768")
    expect(preset).toHaveTextContent("Custom")
    await user.clear(dims)
    await user.type(dims, "1024")
    expect(preset).toHaveTextContent("OpenRouter — BGE-M3 (1024d)")
    await user.click(preset)
    await user.click(screen.getByRole("option", { name: /BGE-M3 \(512d MRL\)/ }))
    expect(dims.value).toBe("512")
    await user.type(url, "/")
    expect(preset).toHaveTextContent("OpenRouter — BGE-M3 (512d MRL)")
    await user.type(url, "beta")
    expect(preset).toHaveTextContent("Custom")
    await user.clear(url)
    await user.type(url, "https://openrouter.ai/api/v1")

    await user.click(screen.getByRole("button", { name: "Save changes" }))
    await screen.findByText(/Cache infrastructure saved/)
    const putBody = stub.requestsTo("/api/v1/system/cache/config").find((r) => r.method === "PUT")?.body as { config: Record<string, unknown> }
    expect(putBody.config).toMatchObject({ embedding_backend: "openai_compat", embedding_base_url: "https://openrouter.ai/api/v1", embedding_model: "baai/bge-m3", embedding_dimensions: 512 })
    expect(preset).toHaveTextContent("OpenRouter — BGE-M3 (512d MRL)")
    expect(consoleError).not.toHaveBeenCalled()
  })

  it("applies the OpenRouter MongoDB rerank preset, saves it with a key, and reads later edits as Custom", async () => {
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {})
    const user = userEvent.setup()
    const base = configFixture({ secrets: { qdrant_configured: true, embedding_configured: true, rerank_configured: false, classifier_configured: true } })
    const stub = installFetchStub((req) => {
      if (req.url === "/api/v1/system/cache/config" && req.method === "GET") return ok(base)
      if (req.url === "/api/v1/system/cache/config" && req.method === "PUT") return ok({ ...base, revision: 2, config: (req.body as { config: CacheSystemConfigResponse["config"] }).config })
      return err(404, { detail: "unexpected" })
    })

    render(<SystemCachePage />)
    const section = await screen.findByRole("region", { name: "Reranker model" })
    const preset = within(section).getByRole("combobox", { name: "Preset" })
    expect(preset).toHaveTextContent("Custom")
    await user.click(preset)
    await user.click(screen.getByRole("option", { name: /MongoDB Rerank 3 Lite/ }))
    expect(within(section).getByRole("combobox", { name: "Reranker provider" })).toHaveTextContent("OpenAI-compatible")
    expect((within(section).getByLabelText("Endpoint URL") as HTMLInputElement).value).toBe("https://openrouter.ai/api/v1")
    expect((within(section).getByLabelText("Model ID") as HTMLInputElement).value).toBe("mongodb/rerank-3-lite")
    const key = within(section).getByLabelText("Reranker API key")
    expect(key).toHaveAccessibleDescription(/Required for OpenRouter and Cohere/)
    await user.type(key, "sk-or-rerank")

    await user.click(screen.getByRole("button", { name: "Save changes" }))
    await screen.findByText("Cache infrastructure saved")
    const putBody = stub.requestsTo("/api/v1/system/cache/config").find((r) => r.method === "PUT")?.body as { config: Record<string, unknown> } & Record<string, unknown>
    expect(putBody.config).toMatchObject({ rerank_backend: "openai_compat", rerank_base_url: "https://openrouter.ai/api/v1", rerank_model: "mongodb/rerank-3-lite" })
    expect(putBody.rerank_api_key).toBe("sk-or-rerank")

    const savedPreset = within(screen.getByRole("region", { name: "Reranker model" })).getByRole("combobox", { name: "Preset" })
    expect(savedPreset).toHaveTextContent("OpenRouter — MongoDB Rerank 3 Lite")
    await user.type(within(screen.getByRole("region", { name: "Reranker model" })).getByLabelText("Model ID"), "-v2")
    expect(savedPreset).toHaveTextContent("Custom")
    expect(consoleError).not.toHaveBeenCalled()
  })

  it("enables a disabled embedder in one step with the Local FastEmbed preset, hiding URL and key fields", async () => {
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {})
    const user = userEvent.setup()
    const base = configFixture()
    installFetchStub((req) => {
      if (req.url === "/api/v1/system/cache/config" && req.method === "GET") return ok({ ...base, config: { ...base.config, embedding_backend: "none" } })
      return err(404, { detail: "unexpected" })
    })

    render(<SystemCachePage />)
    const section = await screen.findByRole("region", { name: "Embedding model" })
    const preset = within(section).getByRole("combobox", { name: "Preset" })
    expect(preset).toHaveTextContent("Choose a preset")
    expect(within(section).queryByRole("spinbutton", { name: "Dimensions" })).toBeNull()

    await user.click(preset)
    await user.click(screen.getByRole("option", { name: /Local FastEmbed/ }))
    expect(preset).toHaveTextContent("Local FastEmbed (CPU)")
    expect(within(section).getByRole("combobox", { name: "Embedding provider" })).toHaveTextContent("FastEmbed")
    expect((within(section).getByLabelText("Model ID") as HTMLInputElement).value).toBe("BAAI/bge-small-en-v1.5")
    expect((within(section).getByRole("spinbutton", { name: "Dimensions" }) as HTMLInputElement).value).toBe("384")
    expect(within(section).queryByLabelText("Endpoint URL")).toBeNull()
    expect(within(section).queryByLabelText("Embedding API key")).toBeNull()
    expect(consoleError).not.toHaveBeenCalled()
  })

  it("disables initial-load Retry button while refreshing and recovers once reload resolves", async () => {
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {})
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
    const retry = await screen.findByRole("button", { name: "Retry" })
    await user.click(retry)
    expect(screen.getByRole("button", { name: "Retry" })).toBeDisabled()

    retryDeferred.resolve(ok(configFixture()))
    await screen.findByRole("combobox", { name: "Vector store" })
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull()
    expect(consoleError).not.toHaveBeenCalled()
  })
})
