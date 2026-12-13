import { afterEach, describe, expect, it, vi } from "vitest"
import { render, screen, waitFor, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { MemoryRouter, useLocation } from "react-router"
import App from "@/App"
import type { CacheSystemConfigResponse } from "@/domains/cache/model/systemCacheTypes"
import { SystemCachePage } from "@/features/system-cache"
import { answerWorkspaceAccess, projectFixture } from "@/test/accessFixtures"
import { agentAccountFixture } from "@/test/authFixtures"
import { installFakeChannel, installImmediateLocks, removeLocks } from "@/test/browserStubs"
import { err, installAuthStub, installFetchStub, ok } from "@/test/fetchMock"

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

    const storedTags = screen.getAllByText("Stored in vault")
    expect(storedTags).toHaveLength(4)
    for (const tag of storedTags) {
      expect(tag.parentElement?.className).toContain("flex")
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

  it("handles 409 conflict recovery with Reload settings, namespace warning, and secret rotation without leaking secrets", async () => {
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {})
    const user = userEvent.setup()
    let current = configFixture()
    let failConflict = true
    const stub = installFetchStub((req) => {
      if (req.url === "/api/v1/system/cache/config" && req.method === "GET") return ok(current)
      if (req.url === "/api/v1/system/cache/config" && req.method === "PUT") {
        if (failConflict) {
          failConflict = false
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
    expect(await screen.findByText("Cache settings changed since you opened this page")).toBeInTheDocument()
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
})
