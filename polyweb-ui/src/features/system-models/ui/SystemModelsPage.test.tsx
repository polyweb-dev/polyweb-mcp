import { afterEach, describe, expect, it, vi } from "vitest"
import { render, screen, waitFor, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { SystemModelsPage } from "@/features/system-models"
import { err, installFetchStub, ok, type RecordedRequest } from "@/test/fetchMock"
import { discoveryFixture, probeFixture, systemModelsFixture } from "@/test/modelsFixtures"

const CONFIG_URL = "/api/v1/system/models/config"
const DISCOVER_URL = "/api/v1/system/models/discover"
const TEST_URL = "/api/v1/system/models/test-connection"
const WAIT = { timeout: 3000 }

type Handler = (req: RecordedRequest) => Response | undefined
function installModelsStub(handlers: { config?: Handler; put?: Handler; discover?: Handler; probe?: Handler } = {}) {
  return installFetchStub((req) => {
    if (req.url === CONFIG_URL && req.method === "GET") return handlers.config?.(req) ?? ok(systemModelsFixture())
    if (req.url === CONFIG_URL && req.method === "PUT") return handlers.put?.(req) ?? ok(systemModelsFixture({ revision: 4 }))
    if (req.url === DISCOVER_URL) {
      return handlers.discover?.(req) ?? ok(discoveryFixture([
        { id: "baai/bge-m3", name: "BGE-M3", dimensions: 1024, context_length: 8192 },
        { id: "openai/text-embedding-3-small", name: "Text Embedding 3 Small", dimensions: 1536, pricing: { prompt: "0.00000002" } },
      ]))
    }
    if (req.url === TEST_URL) return handlers.probe?.(req) ?? ok(probeFixture())
    return err(404, { detail: "unexpected" })
  })
}

const discoverCalls = (stub: { requests: RecordedRequest[] }) => stub.requests.filter((r) => r.url === DISCOVER_URL)
const models = () => within(screen.getByRole("radiogroup", { name: "Models" }))
const findModel = async (name: RegExp) =>
  within(await screen.findByRole("radiogroup", { name: "Models" }, WAIT)).findByRole("radio", { name }, WAIT)
const providers = () => within(screen.getByRole("group", { name: "Provider" }))

async function renderPage() {
  const user = userEvent.setup()
  render(<SystemModelsPage />)
  await screen.findByRole("heading", { name: "Models" })
  await screen.findByRole("tab", { name: /Embeddings/ })
  return user
}

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe("SystemModelsPage embeddings", () => {
  it("shows capability tabs with live status, the saved provider, the stored key, and discovered models with an Active badge", async () => {
    const stub = installModelsStub()
    await renderPage()

    expect(screen.getByRole("tab", { name: "Embeddings, on" })).toHaveAttribute("aria-selected", "true")
    expect(screen.getByRole("tab", { name: "Reranking, off" })).toBeInTheDocument()
    expect(screen.getByRole("tab", { name: "Decisions, off" })).toBeInTheDocument()
    expect(screen.getByRole("switch", { name: "Enable embeddings" })).toHaveAttribute("aria-checked", "true")
    expect(screen.getByRole("radio", { name: /Bring your own key/ })).toBeChecked()
    expect(providers().getByRole("button", { name: /OpenRouter/ })).toHaveAttribute("aria-pressed", "true")
    expect(providers().queryByRole("button", { name: /FastEmbed/ })).toBeNull()
    expect(screen.getByText("Stored in vault")).toBeInTheDocument()
    expect(screen.getByText("****wxyz")).toBeInTheDocument()
    // A stored key is not a verified key: the check mark stays decorative.
    expect(screen.queryByLabelText("Key verified")).toBeNull()
    expect(screen.getByRole("link", { name: /Get your API key/ })).toHaveAttribute("href", "https://openrouter.ai/keys")

    const active = await findModel(/BGE-M3/)
    expect(active).toBeChecked()
    expect(active.closest("label")).toHaveTextContent("Active")
    expect(active.closest("label")).toHaveTextContent("8K context, 1024d")
    expect(models().getByRole("radio", { name: /Text Embedding 3 Small/ }).closest("label")).toHaveTextContent("$0.02 / 1M prompt")
    expect(discoverCalls(stub)[0]?.body).toEqual({ capability: "embedding", provider_preset: "openrouter", deployment_mode: "cloud", base_url: "https://openrouter.ai/api/v1" })
    expect(screen.queryByRole("region", { name: "Unsaved changes" })).toBeNull()
  })

  it("warns about the vector fingerprint when the model changes and saves only the embedding binding without echoing the key", async () => {
    const stub = installModelsStub({ put: () => ok(systemModelsFixture({ revision: 4, embedding_fingerprint: "openai/text-embedding-3-small:1536" })) })
    const user = await renderPage()

    await user.click(await findModel(/Text Embedding 3 Small/))
    expect(screen.getByText(/Saving this embedding change starts a fresh vector namespace/)).toHaveTextContent("baai/bge-m3:1024")
    expect(screen.getByLabelText("Dimensions")).toHaveValue(1536)
    const saveBar = screen.getByRole("region", { name: "Unsaved changes" })
    expect(saveBar).toHaveTextContent("2 unsaved changes")

    await user.click(within(saveBar).getByRole("button", { name: "Save changes" }))
    await screen.findByText("Model settings saved. A new vector namespace is active for the updated embedding model")
    const put = stub.requests.find((r) => r.method === "PUT")
    expect(put?.body).toEqual({
      expected_revision: 3,
      embedding: {
        enabled: true, deployment_mode: "cloud", provider_preset: "openrouter", backend: "openai_compat", base_url: "https://openrouter.ai/api/v1",
        model: "openai/text-embedding-3-small", dimensions: 1536, timeout_ms: 5000,
      },
    })
    expect(screen.queryByRole("region", { name: "Unsaved changes" })).toBeNull()
  })

  it("filters a large catalog and falls back to a hand-typed model id", async () => {
    const many = Array.from({ length: 12 }, (_, i) => ({ id: `vendor/embed-${i}`, name: `Embed ${i}` }))
    installModelsStub({ discover: () => ok(discoveryFixture([...many, { id: "baai/bge-m3", name: "BGE-M3", dimensions: 1024 }])) })
    const user = await renderPage()

    await user.type(await screen.findByRole("searchbox", { name: "Search models" }, WAIT), "embed 1")
    expect(models().getAllByRole("radio").map((r) => r.getAttribute("value"))).toEqual(["vendor/embed-1", "vendor/embed-10", "vendor/embed-11"])

    await user.type(screen.getByLabelText("Custom model ID"), "vendor/private-model")
    expect(screen.getByRole("region", { name: "Unsaved changes" })).toHaveTextContent("1 unsaved change")
    expect(models().queryByRole("radio", { checked: true })).toBeNull()
  })

  it("keeps a hand-typed model id editable when it matches a listed model", async () => {
    installModelsStub()
    const user = await renderPage()

    const manual = await screen.findByLabelText("Custom model ID", {}, WAIT)
    await user.type(manual, "openai/text-embedding-3-small")
    expect(manual).toHaveValue("openai/text-embedding-3-small")
    expect(models().getByRole("radio", { name: /Text Embedding 3 Small/ })).toBeChecked()
  })

  it("explains an empty catalog with the server's note instead of discarding it", async () => {
    installModelsStub({ discover: () => ok(discoveryFixture([], { error: "This provider serves one fixed model." })) })
    await renderPage()

    expect(await screen.findByText("This provider serves one fixed model. Enter a model ID below", {}, WAIT)).toBeInTheDocument()
    expect(screen.queryByRole("alert")).toBeNull()
  })

  it("shows the endpoint rejection banner and retries discovery with a forced refresh", async () => {
    const stub = installModelsStub({ discover: () => ok(discoveryFixture([], { ok: false, status_code: 401, error: "unauthorized" })) })
    const user = await renderPage()

    const alert = await screen.findByRole("alert", {}, WAIT)
    expect(alert).toHaveTextContent("Endpoint rejected the request (401). Add an API key or adjust the server's auth settings")
    expect(screen.getByLabelText("Custom model ID")).toHaveValue("baai/bge-m3")
    await user.click(within(alert).getByRole("button", { name: "Retry" }))
    await waitFor(() => expect(discoverCalls(stub)).toHaveLength(2))
    expect(discoverCalls(stub)[1]?.body).toMatchObject({ refresh: true })
  })

  it("warns that a new endpoint origin drops the stored key", async () => {
    installModelsStub()
    const user = await renderPage()

    const url = screen.getByLabelText("Endpoint URL")
    await user.clear(url)
    await user.type(url, "https://gateway.internal.example/v1")
    expect(screen.getByText(/The stored key belongs to the previous endpoint/)).toBeInTheDocument()
    await user.type(screen.getByLabelText("API key"), "sk-new")
    expect(screen.queryByText(/The stored key belongs to the previous endpoint/)).toBeNull()
  })
})

describe("SystemModelsPage reranking and decisions", () => {
  it("enables reranking, switches to a cloud provider, and runs the studio with a typed key and documents", async () => {
    const stub = installModelsStub({
      discover: (req) => ok(discoveryFixture([{ id: "rerank-v3.5", name: "Rerank v3.5" }], { provider_preset: (req.body as { provider_preset: string }).provider_preset, capability: "rerank" })),
      probe: () => ok(probeFixture({ capability: "rerank", dimensions: null, configured_dimensions: null, score: 0.8123 })),
    })
    const user = await renderPage()

    await user.click(screen.getByRole("tab", { name: /Reranking/ }))
    expect(screen.getByText(/Reranking is off/)).toBeInTheDocument()
    await user.click(screen.getByRole("switch", { name: "Enable reranking" }))
    expect(screen.getByRole("tab", { name: "Reranking, on" })).toBeInTheDocument()
    expect(screen.getByRole("radio", { name: /Local/ })).toBeDisabled()

    await user.click(screen.getByRole("radio", { name: /Bring your own key/ }))
    await user.click(providers().getByRole("button", { name: /Cohere/ }))
    expect(screen.getByLabelText("Endpoint URL")).toHaveValue("https://api.cohere.com")
    expect(screen.getByRole("link", { name: /Get your API key/ })).toHaveAttribute("href", "https://dashboard.cohere.com/api-keys")
    await user.type(screen.getByLabelText("API key"), "co-secret")
    await user.click(await findModel(/Rerank v3.5/))

    expect(screen.getByRole("form", { name: "Test reranking" })).toBeInTheDocument()
    await user.type(screen.getByLabelText("Query"), "cancel asyncio task")
    await user.type(screen.getByLabelText("Documents, one per line"), "Task.cancel() stops a task{enter}Paris weather")
    await user.click(screen.getByRole("button", { name: "Rerank documents" }))
    expect(await screen.findByText("0.8123")).toBeInTheDocument()
    expect(stub.requests.find((r) => r.url === TEST_URL)?.body).toEqual({
      capability: "rerank", provider_preset: "cohere", deployment_mode: "cloud", backend: "cohere_v2", base_url: "https://api.cohere.com", model: "rerank-v3.5",
      dimensions: null, timeout_ms: 5000, api_key: "co-secret", query: "cancel asyncio task", documents: ["Task.cancel() stops a task", "Paris weather"],
    })
  })

  it("turns Decisions on with a provider and shows the decision readout", async () => {
    installModelsStub({
      discover: () => ok(discoveryFixture([{ id: "typesafe/jev-1.14", name: "Jev 1.14" }], { capability: "decisions" })),
      probe: () => ok(probeFixture({ capability: "decisions", dimensions: null, configured_dimensions: null, score: 0.93, decision: { category: "realtime", cacheable: false } })),
    })
    const user = await renderPage()

    await user.click(screen.getByRole("tab", { name: /Decisions/ }))
    expect(screen.getByText(/Built-in heuristic rules classify queries/)).toBeInTheDocument()
    await user.click(screen.getByRole("switch", { name: "Enable decisions" }))
    expect(screen.getByRole("radio", { name: /Local/ })).toBeDisabled()
    await user.click(screen.getByRole("radio", { name: /Bring your own key/ }))
    expect(providers().getByRole("button", { name: /OpenRouter/ })).toHaveAttribute("aria-pressed", "true")

    await user.type(screen.getByLabelText("Query"), "bitcoin price now")
    await user.click(screen.getByRole("button", { name: "Run decision" }))
    expect(await screen.findByText("Real-time")).toBeInTheDocument()
    expect(screen.getByText("Cacheable").nextSibling).toHaveTextContent("No")
  })
})

describe("SystemModelsPage custom endpoints", () => {
  it("configures a custom TEI reranker with the editable protocol and discovers once, only after a URL settles", async () => {
    const stub = installModelsStub({ discover: () => ok(discoveryFixture([], { capability: "rerank", provider_preset: "custom" })) })
    const user = await renderPage()

    await user.click(screen.getByRole("tab", { name: /Reranking/ }))
    await user.click(screen.getByRole("switch", { name: "Enable reranking" }))
    expect(screen.getByRole("radio", { name: /Custom endpoint/ })).toBeChecked()
    expect(screen.getByText("Enter an endpoint URL to list its models")).toBeInTheDocument()
    expect(document.getElementById("models-rerank-url-error")).toBeInTheDocument()
    expect(screen.queryByText(/Could not load models/)).toBeNull()

    const protocol = screen.getByRole("combobox", { name: "Protocol" })
    expect(protocol).toHaveTextContent("OpenAI-compatible")
    await user.click(protocol)
    await user.click(screen.getByRole("option", { name: "TEI" }))
    expect(protocol).toHaveTextContent("TEI")
    const rerankDiscoverCalls = () => discoverCalls(stub).filter((r) => (r.body as { capability?: string } | undefined)?.capability === "rerank")
    await user.type(screen.getByLabelText("Custom model ID"), "BAAI/bge-reranker-v2-m3")
    expect(rerankDiscoverCalls()).toHaveLength(0)

    await user.type(screen.getByLabelText("Endpoint URL"), "http://tei.internal:8080")
    expect(document.getElementById("models-rerank-url-error")).toBeNull()
    expect(await screen.findByText("No models available. Enter a model ID below", {}, WAIT)).toBeInTheDocument()
    expect(rerankDiscoverCalls()).toHaveLength(1)
    expect(rerankDiscoverCalls()[0]?.body).toEqual({ capability: "rerank", provider_preset: "custom", deployment_mode: "custom", base_url: "http://tei.internal:8080" })

    await user.click(within(screen.getByRole("region", { name: "Unsaved changes" })).getByRole("button", { name: "Save changes" }))
    await screen.findByText("Model settings saved")
    expect(stub.requests.find((r) => r.method === "PUT")?.body).toEqual({
      expected_revision: 3,
      rerank: {
        enabled: true, deployment_mode: "custom", provider_preset: "custom", backend: "tei", base_url: "http://tei.internal:8080", model: "BAAI/bge-reranker-v2-m3",
        dimensions: null, timeout_ms: 5000,
      },
    })
  })
})

describe("SystemModelsPage secret hygiene", () => {
  const SECRET = "sk-or/v1+secret=key"
  const ENCODED = encodeURIComponent(SECRET)

  it("scrubs the typed key, literal and URL-encoded, from save errors", async () => {
    installModelsStub({ put: () => err(422, { detail: `upstream rejected ${SECRET} (sent as ${ENCODED})` }) })
    const user = await renderPage()

    await user.type(screen.getByLabelText("API key"), SECRET)
    await user.click(screen.getByRole("button", { name: "Save changes" }))
    expect(await screen.findByText(/rejected \[redacted\] \(sent as \[redacted\]\)/)).toBeInTheDocument()
    expect(document.body.textContent).not.toContain(SECRET)
    expect(document.body.textContent).not.toContain(ENCODED)
  })
})

describe("SystemModelsPage save safety", () => {
  it("keeps the draft and offers a reload when the config changed elsewhere", async () => {
    installModelsStub({ put: () => err(409, { detail: { code: "SETTINGS_CONFLICT", message: "changed" } }) })
    const user = await renderPage()

    await user.click(screen.getByRole("switch", { name: "Allow private network endpoints" }))
    await user.click(screen.getByRole("button", { name: "Save changes" }))
    const alert = await screen.findByText("Model settings changed since you opened this page")
    const reloadBtn = within(alert.closest("[role=alert]") as HTMLElement).getByRole("button", { name: "Reload settings" })
    expect(reloadBtn).toBeInTheDocument()
    expect(screen.getByRole("region", { name: "Unsaved changes" })).toHaveTextContent("1 unsaved change")
    await user.click(reloadBtn)
    await waitFor(() => expect(screen.queryByText("Model settings changed since you opened this page")).toBeNull())
  })

  it("blocks saving an invalid endpoint URL", async () => {
    const stub = installModelsStub()
    const user = await renderPage()

    const url = screen.getByLabelText("Endpoint URL")
    await user.clear(url)
    await user.type(url, "not a url")
    expect(screen.getByRole("region", { name: "Unsaved changes" })).toHaveTextContent("1 field to fix")
    await user.click(screen.getByRole("button", { name: "Save changes" }))
    expect(await screen.findByText("Fix the highlighted fields before saving")).toBeInTheDocument()
    expect(stub.requests.some((r) => r.method === "PUT")).toBe(false)
  })

  it("recovers from an initial config load 500 via Retry and resets unsaved edits on Discard", async () => {
    let gets = 0
    installModelsStub({ config: () => (++gets === 1 ? err(500, { detail: "down" }) : ok(systemModelsFixture())) })
    const user = userEvent.setup()
    render(<SystemModelsPage />)
    expect(await screen.findByText("Could not load model settings")).toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Retry" }))
    expect(await screen.findByRole("tab", { name: /Embeddings/ })).toBeInTheDocument()

    const toggle = screen.getByRole("switch", { name: "Allow private network endpoints" })
    expect(toggle).toHaveAttribute("aria-checked", "true")
    await user.click(toggle)
    expect(toggle).toHaveAttribute("aria-checked", "false")
    await user.click(within(screen.getByRole("region", { name: "Unsaved changes" })).getByRole("button", { name: "Discard" }))
    expect(toggle).toHaveAttribute("aria-checked", "true")
    expect(screen.queryByRole("region", { name: "Unsaved changes" })).not.toBeInTheDocument()
  })
})
