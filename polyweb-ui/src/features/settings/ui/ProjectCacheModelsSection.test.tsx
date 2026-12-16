import { afterEach, describe, expect, it, vi } from "vitest"
import { screen, waitFor, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import type { ProjectCacheModelOverrides, ProjectCacheModelsResponse } from "@/domains/cache"
import { err, ok } from "@/test/fetchMock"
import type { RecordedRequest } from "@/test/fetchMock"
import { PROJECT_ADMIN_PERMISSIONS, PROJECT_ALPHA_ID, PROJECT_MEMBER_PERMISSIONS } from "@/test/accessFixtures"
import { settingsResolutionFixture } from "@/test/settingsFixtures"
import { installWorkspaceStub, leakedAnywhere, renderInProject } from "@/test/workspaceHarness"
import { ProjectSettingsPage } from "./ProjectSettingsPage"

const SETTINGS_URL = `/api/v1/projects/${PROJECT_ALPHA_ID}/settings`
const MODELS_URL = `/api/v1/projects/${PROJECT_ALPHA_ID}/cache/models`
const PROBE_URL = `${MODELS_URL}/test-connection`
const CACHING_ROUTE = `/p/${PROJECT_ALPHA_ID}/settings?tab=caching`
const ORAI_V1 = "https://openrouter.ai/api/v1"

const INHERIT_ALL: ProjectCacheModelOverrides = {
  rerank_backend: null, rerank_base_url: null, rerank_model: null, classifier_backend: null, classifier_base_url: null, classifier_model: null,
}

function modelsFixture(overrides: { revision?: number; config?: Partial<ProjectCacheModelOverrides>; secrets?: Partial<ProjectCacheModelsResponse["secrets"]> } = {}): ProjectCacheModelsResponse {
  return {
    project_id: PROJECT_ALPHA_ID,
    revision: overrides.revision ?? 4,
    config: { ...INHERIT_ALL, ...overrides.config },
    system_defaults: {
      rerank_backend: "openai_compat", rerank_base_url: ORAI_V1, rerank_model: "mongodb/rerank-3-lite",
      classifier_backend: "heuristic", classifier_base_url: null, classifier_model: null,
    },
    secrets: { rerank_configured: false, classifier_configured: false, ...overrides.secrets },
  }
}

type Handler = (req: RecordedRequest) => Response | undefined
function installModelsStub(options: { models?: ProjectCacheModelsResponse; onModels?: Handler; onProbe?: Handler; onSettings?: Handler; permissions?: readonly string[] } = {}) {
  return installWorkspaceStub(
    (req) => {
      if (req.url === SETTINGS_URL) return options.onSettings?.(req) ?? ok(settingsResolutionFixture({ projectId: PROJECT_ALPHA_ID }))
      if (req.url === MODELS_URL) return options.onModels?.(req) ?? ok(options.models ?? modelsFixture())
      if (req.url === PROBE_URL) return options.onProbe?.(req) ?? err(404, null)
      return err(404, null)
    },
    options.permissions === undefined ? {} : { projectPermissions: options.permissions }
  )
}

const card = (name: "Reranker" | "Volatility classifier") => within(screen.getByRole("region", { name: `${name} override` }))
const puts = (stub: { requests: RecordedRequest[] }, url = MODELS_URL) => stub.requests.filter((r) => r.method === "PUT" && r.url === url)
const pendingRegion = () => within(screen.getByRole("region", { name: "Unsaved model overrides" }))

/** Render the Caching tab and wait until both override cards show. */
async function renderCaching() {
  renderInProject(<ProjectSettingsPage accountId="acc" />, PROJECT_ALPHA_ID, CACHING_ROUTE)
  await screen.findByRole("region", { name: "Reranker override" })
  await screen.findByRole("region", { name: "Volatility classifier override" })
}

async function choose(user: ReturnType<typeof userEvent.setup>, combobox: HTMLElement, option: RegExp) {
  await user.click(combobox)
  await user.click(screen.getByRole("option", { name: option }))
}

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe("ProjectCacheModelsSection inherit view", () => {
  it("shows both models following the system with the embeddings note and no endpoint fields", async () => {
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {})
    installModelsStub()
    await renderCaching()

    expect(await screen.findByRole("heading", { level: 3, name: "Cache model overrides" })).toBeInTheDocument()
    expect(screen.getByText(/Embeddings stay system-managed to preserve vector-space consistency/)).toBeInTheDocument()
    const reranker = card("Reranker")
    expect(reranker.getByRole("combobox", { name: "Reranker provider" })).toHaveTextContent("Inherit system (OpenAI-compatible)")
    expect(reranker.getByText("System default")).toBeInTheDocument()
    expect(reranker.getByText(/^Using system default:/)).toHaveTextContent("Using system default: OpenAI-compatible · mongodb/rerank-3-lite")
    expect(reranker.getByRole("combobox", { name: "Preset" })).toHaveTextContent("Choose a preset to override")
    expect(reranker.queryByLabelText("Endpoint URL")).toBeNull()
    expect(reranker.queryByRole("button", { name: "Test connection" })).toBeNull()

    const classifier = card("Volatility classifier")
    expect(classifier.getByRole("combobox", { name: "Classifier provider" })).toHaveTextContent("Inherit system (Heuristic)")
    expect(classifier.getByText(/^Using system default:/)).toHaveTextContent("Using system default: Heuristic")
    expect(screen.queryByRole("region", { name: "Unsaved model overrides" })).toBeNull()
    expect(errorSpy).not.toHaveBeenCalled()
  })

  it("is read-only without settings.write and still shows what the project uses", async () => {
    installModelsStub({
      permissions: PROJECT_MEMBER_PERMISSIONS,
      models: modelsFixture({ config: { classifier_backend: "systemone_http", classifier_base_url: "http://localhost:8090", classifier_model: "typesafe/jev-1.14" } }),
    })
    await renderCaching()
    const classifier = screen.getByRole("region", { name: "Volatility classifier override" })
    expect(within(classifier).getByText("SystemOne HTTP")).toBeInTheDocument()
    expect(within(classifier).getByText("http://localhost:8090")).toBeInTheDocument()
    expect(within(classifier).getByText("Project override")).toBeInTheDocument()
    expect(card("Reranker").getByText("Inherit system (OpenAI-compatible)")).toBeInTheDocument()
    expect(screen.queryByRole("combobox")).toBeNull()
    expect(screen.queryByRole("textbox")).toBeNull()
    expect(screen.queryByRole("button", { name: "Test connection" })).toBeNull()
  })
})

describe("ProjectCacheModelsSection editing", () => {
  it("overrides the reranker with one preset click, reads edits as Custom, and saves the exact payload with a write-only key", async () => {
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {})
    const saved = modelsFixture({
      revision: 5, secrets: { rerank_configured: true },
      config: { rerank_backend: "openai_compat", rerank_base_url: ORAI_V1, rerank_model: "mongodb/rerank-3-lite-v2" },
    })
    const stub = installModelsStub({
      onModels: (req) => (req.method === "PUT" ? ok(saved) : undefined),
      onSettings: (req) => (req.method === "PUT" ? ok(settingsResolutionFixture({ projectId: PROJECT_ALPHA_ID, projectRevision: 6 })) : undefined),
    })
    const user = userEvent.setup()
    await renderCaching()

    await choose(user, card("Reranker").getByRole("combobox", { name: "Preset" }), /^OpenRouter — MongoDB Rerank 3 Lite/)
    const reranker = card("Reranker")
    expect(reranker.getByRole("combobox", { name: "Reranker provider" })).toHaveTextContent("OpenAI-compatible")
    expect(reranker.getByText("Project override")).toBeInTheDocument()
    expect(reranker.getByRole("combobox", { name: "Preset" })).toHaveTextContent("OpenRouter — MongoDB Rerank 3 Lite")
    expect(reranker.getByLabelText("Endpoint URL")).toHaveValue(ORAI_V1)
    const model = reranker.getByLabelText("Model ID")
    expect(model).toHaveValue("mongodb/rerank-3-lite")

    await user.type(model, "-v2")
    expect(reranker.getByRole("combobox", { name: "Preset" })).toHaveTextContent("Custom")
    const key = reranker.getByLabelText("Reranker API key")
    expect(key).toHaveAttribute("autocomplete", "off")
    expect(key).toHaveAttribute("data-1p-ignore")
    expect(key).toHaveAttribute("data-lpignore", "true")
    await user.type(key, "sk-or-v1-rerank")
    expect(pendingRegion().getByText("4 unsaved changes")).toBeInTheDocument()

    await user.click(pendingRegion().getByRole("button", { name: "Save overrides" }))
    expect(await screen.findByText("Cache model overrides saved")).toBeInTheDocument()
    expect(puts(stub)[0]?.body).toEqual({
      expected_revision: 4,
      config: { ...INHERIT_ALL, rerank_backend: "openai_compat", rerank_base_url: ORAI_V1, rerank_model: "mongodb/rerank-3-lite-v2" },
      rerank_api_key: "sk-or-v1-rerank",
      clear_rerank_api_key: false,
      clear_classifier_api_key: false,
    })
    expect(card("Reranker").getByText("Stored in vault")).toBeInTheDocument()
    expect(card("Reranker").getByLabelText("Reranker API key")).toHaveValue("")
    expect(leakedAnywhere("sk-or-v1-rerank")).toEqual([])

    // The page adopts the revision the models save returned, so its next save is not a false conflict.
    const ttl = screen.getByRole("spinbutton", { name: "Cache lifetime (seconds)" })
    await user.clear(ttl)
    await user.type(ttl, "450")
    await user.click(within(screen.getByRole("region", { name: "Unsaved changes" })).getByRole("button", { name: "Save changes" }))
    expect(await screen.findByText("Settings saved")).toBeInTheDocument()
    expect(puts(stub, SETTINGS_URL)[0]?.body).toMatchObject({ expected_revision: 5 })
    await waitFor(() => expect(stub.requests.filter((r) => r.method === "GET" && r.url === MODELS_URL)).toHaveLength(2))
    expect(errorSpy).not.toHaveBeenCalled()
  })

  it("overrides the classifier with the keyless local preset, tests it, then returns it to the system default", async () => {
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {})
    const local = { classifier_backend: "systemone_http", classifier_base_url: "http://localhost:8090", classifier_model: "typesafe/jev-1.14" } as const
    let current = modelsFixture()
    const stub = installModelsStub({
      onModels: (req) => {
        if (req.method !== "PUT") return ok(current)
        const body = req.body as { config: ProjectCacheModelOverrides }
        current = modelsFixture({ revision: current.revision + 1, config: body.config })
        return ok(current)
      },
      onProbe: () => ok({
        target: "classifier", ok: true, latency_ms: 12.4, detail: "SystemOne ready", detected_dimensions: null,
        configured_dimensions: null, dimension_mismatch: false, tested_at: "2026-12-15T00:00:00Z",
      }),
    })
    const user = userEvent.setup()
    await renderCaching()

    await choose(user, card("Volatility classifier").getByRole("combobox", { name: "Preset" }), /^Local SystemOne HTTP/)
    const classifier = card("Volatility classifier")
    expect(classifier.getByRole("combobox", { name: "Classifier provider" })).toHaveTextContent("SystemOne HTTP")
    expect(classifier.getByLabelText("Endpoint URL")).toHaveValue("http://localhost:8090")

    await user.click(classifier.getByRole("button", { name: "Test connection" }))
    expect(await classifier.findByText("Reachable")).toBeInTheDocument()
    expect(stub.requests.find((r) => r.url === PROBE_URL)?.body).toEqual({ target: "classifier", ...local })

    await user.click(pendingRegion().getByRole("button", { name: "Save overrides" }))
    expect(await screen.findByText("Cache model overrides saved")).toBeInTheDocument()
    expect(puts(stub)[0]?.body).toEqual({ expected_revision: 4, config: { ...INHERIT_ALL, ...local }, clear_rerank_api_key: false, clear_classifier_api_key: false })

    await choose(user, card("Volatility classifier").getByRole("combobox", { name: "Classifier provider" }), /^Inherit system \(Heuristic\)/)
    expect(card("Volatility classifier").getByText(/^Using system default:/)).toHaveTextContent("Heuristic")
    await user.click(pendingRegion().getByRole("button", { name: "Save overrides" }))
    await waitFor(() => expect(puts(stub)).toHaveLength(2))
    expect(puts(stub)[1]?.body).toEqual({ expected_revision: 5, config: INHERIT_ALL, clear_rerank_api_key: false, clear_classifier_api_key: false })
    expect(await card("Volatility classifier").findByText("System default")).toBeInTheDocument()
    expect(errorSpy).not.toHaveBeenCalled()
  })

  it("locks the key slot without credentials.manage_private and still saves non-secret edits without key fields", async () => {
    const stub = installModelsStub({
      permissions: PROJECT_ADMIN_PERMISSIONS.filter((p) => p !== "credentials.manage_private"),
      models: modelsFixture({ secrets: { rerank_configured: true }, config: { rerank_backend: "cohere_v2", rerank_base_url: "https://api.cohere.com", rerank_model: "rerank-v3.5" } }),
      onModels: (req) => (req.method === "PUT" ? ok(modelsFixture({ revision: 5 })) : undefined),
    })
    const user = userEvent.setup()
    await renderCaching()

    const key = card("Reranker").getByLabelText("Reranker API key")
    expect(key).toBeDisabled()
    expect(key).toHaveAccessibleDescription("Changing this key needs permission to manage private credentials")
    expect(card("Reranker").getByText("Stored in vault")).toBeInTheDocument()
    expect(card("Reranker").queryByRole("checkbox", { name: "Clear stored key on save" })).toBeNull()

    const model = card("Reranker").getByLabelText("Model ID")
    await user.clear(model)
    await user.type(model, "rerank-v4.0")
    await user.click(pendingRegion().getByRole("button", { name: "Save overrides" }))
    await waitFor(() => expect(puts(stub)).toHaveLength(1))
    expect(puts(stub)[0]?.body).toEqual({
      expected_revision: 4,
      config: { ...INHERIT_ALL, rerank_backend: "cohere_v2", rerank_base_url: "https://api.cohere.com", rerank_model: "rerank-v4.0" },
    })
  })

  it("asks for a reload on a stale revision and restarts from the fresh overrides", async () => {
    let gets = 0
    installModelsStub({
      onModels: (req) => {
        if (req.method === "PUT") return err(409, { detail: { code: "SETTINGS_REVISION_CONFLICT", message: "stale" } })
        gets += 1
        return ok(gets === 1 ? modelsFixture() : modelsFixture({ revision: 7, config: { rerank_backend: "none" } }))
      },
    })
    const user = userEvent.setup()
    await renderCaching()

    await choose(user, card("Reranker").getByRole("combobox", { name: "Reranker provider" }), /^TEI/)
    await user.click(pendingRegion().getByRole("button", { name: "Save overrides" }))
    expect(await screen.findByText("Project settings changed since you opened them")).toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Reload overrides" }))
    await waitFor(() => expect(card("Reranker").getByRole("combobox", { name: "Reranker provider" })).toHaveTextContent("Disabled"))
    expect(card("Reranker").getByText(/Reranking is off for this project/)).toBeInTheDocument()
    expect(screen.queryByText("Project settings changed since you opened them")).toBeNull()
    expect(screen.queryByRole("region", { name: "Unsaved model overrides" })).toBeNull()
  })
})

describe("ProjectCacheModelsSection secret hygiene", () => {
  const SECRET = "sk-or/v1+secret=key"
  const ENCODED = encodeURIComponent(SECRET)
  const overridden = modelsFixture({ config: { rerank_backend: "openai_compat", rerank_base_url: ORAI_V1, rerank_model: "mongodb/rerank-3-lite" } })

  it("scrubs the typed key, literal and URL-encoded, from save errors", async () => {
    installModelsStub({
      models: overridden,
      onModels: (req) => (req.method === "PUT" ? err(422, { detail: `upstream rejected ${SECRET} (sent as ${ENCODED})` }) : undefined),
    })
    const user = userEvent.setup()
    await renderCaching()
    await user.type(card("Reranker").getByLabelText("Reranker API key"), SECRET)
    await user.click(pendingRegion().getByRole("button", { name: "Save overrides" }))

    expect(await screen.findByRole("alert")).toHaveTextContent("Upstream rejected [redacted] (sent as [redacted])")
    expect(document.body.textContent).not.toContain(SECRET)
    expect(document.body.textContent).not.toContain(ENCODED)
  })

  it("scrubs the typed key from probe details and probe failures", async () => {
    let probes = 0
    const stub = installModelsStub({
      models: overridden,
      onProbe: () => {
        probes += 1
        return probes === 1
          ? ok({ target: "rerank", ok: false, latency_ms: 40, detail: `401 for key ${SECRET}`, detected_dimensions: null, configured_dimensions: null, dimension_mismatch: false, tested_at: "2026-12-15T00:00:00Z" })
          : err(400, { detail: `bad header Bearer%20${ENCODED}` })
      },
    })
    const user = userEvent.setup()
    await renderCaching()
    await user.type(card("Reranker").getByLabelText("Reranker API key"), SECRET)

    await user.click(card("Reranker").getByRole("button", { name: "Test connection" }))
    expect(await card("Reranker").findByText("401 for key [redacted]")).toBeInTheDocument()
    expect(stub.requests.find((r) => r.url === PROBE_URL)?.body).toEqual({
      target: "rerank", rerank_backend: "openai_compat", rerank_base_url: ORAI_V1, rerank_model: "mongodb/rerank-3-lite", rerank_api_key: SECRET,
    })

    await user.click(card("Reranker").getByRole("button", { name: "Test connection" }))
    expect(await card("Reranker").findByText(/^bad header Bearer%20\[redacted\]$/i)).toBeInTheDocument()
    expect(document.body.textContent).not.toContain(SECRET)
    expect(document.body.textContent).not.toContain(ENCODED)
  })

  it("clears a typed draft key on preset/origin switch and clears dirty state when reverting to inherit", async () => {
    const stub = installModelsStub({
      onProbe: () => ok({ target: "rerank", ok: true, latency_ms: 8, detail: "ok", detected_dimensions: null, configured_dimensions: null, dimension_mismatch: false, tested_at: "2026-12-15T00:00:00Z" }),
    })
    const user = userEvent.setup()
    await renderCaching()

    await choose(user, card("Reranker").getByRole("combobox", { name: "Preset" }), /^OpenRouter — MongoDB Rerank 3 Lite/)
    await user.type(card("Reranker").getByLabelText("Reranker API key"), "sk-openrouter-draft-only")
    expect(card("Reranker").getByLabelText("Reranker API key")).toHaveValue("sk-openrouter-draft-only")

    // Switching to another provider/origin clears the typed key so it cannot leak to the new endpoint.
    await choose(user, card("Reranker").getByRole("combobox", { name: "Preset" }), /^Local TEI — MS MARCO MiniLM/)
    expect(card("Reranker").getByLabelText("Reranker API key")).toHaveValue("")
    await user.click(card("Reranker").getByRole("button", { name: "Test connection" }))
    await waitFor(() => expect(stub.requests.some((r) => r.url === PROBE_URL)).toBe(true))
    expect(stub.requests.find((r) => r.url === PROBE_URL)?.body).not.toHaveProperty("rerank_api_key")

    // Typing a key then returning to Inherit clears dirty state completely (zero phantom unsaved changes).
    await user.type(card("Reranker").getByLabelText("Reranker API key"), "sk-tei-draft")
    await choose(user, card("Reranker").getByRole("combobox", { name: "Reranker provider" }), /^Inherit system/)
    expect(screen.queryByRole("region", { name: "Unsaved model overrides" })).toBeNull()
  })

  it("scrubs lowercase percent-encoded and slash-preserving secret variants", async () => {
    const lowerEncoded = ENCODED.toLowerCase()
    const slashPreserved = ENCODED.replace(/%2F/gi, "/")
    installModelsStub({
      models: overridden,
      onModels: (req) => (req.method === "PUT" ? err(422, { detail: `err ${lowerEncoded} and ${slashPreserved}` }) : undefined),
    })
    const user = userEvent.setup()
    await renderCaching()
    await user.type(card("Reranker").getByLabelText("Reranker API key"), SECRET)
    await user.click(pendingRegion().getByRole("button", { name: "Save overrides" }))

    expect(await screen.findByRole("alert")).toHaveTextContent("Err [redacted] and [redacted]")
    expect(document.body.textContent).not.toContain(lowerEncoded)
    expect(document.body.textContent).not.toContain(slashPreserved)
  })
})
