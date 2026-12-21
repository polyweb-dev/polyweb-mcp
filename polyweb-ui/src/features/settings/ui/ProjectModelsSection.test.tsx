import { afterEach, describe, expect, it, vi } from "vitest"
import { screen, waitFor, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import type { ProjectModelsConfig } from "@/domains/models"
import { err, ok, type RecordedRequest } from "@/test/fetchMock"
import { PROJECT_ADMIN_PERMISSIONS, PROJECT_ALPHA_ID, PROJECT_MEMBER_PERMISSIONS, SYSTEM_ADMIN_PERMISSIONS } from "@/test/accessFixtures"
import { bindingFixture, discoveryFixture, probeFixture, projectModelsFixture, systemModelsFixture } from "@/test/modelsFixtures"
import { settingsResolutionFixture } from "@/test/settingsFixtures"
import { installWorkspaceStub, leakedAnywhere, renderInProject } from "@/test/workspaceHarness"
import { ProjectSettingsPage } from "./ProjectSettingsPage"

const SETTINGS_URL = `/api/v1/projects/${PROJECT_ALPHA_ID}/settings`
const MODELS_URL = `/api/v1/projects/${PROJECT_ALPHA_ID}/models/config`
const SYSTEM_URL = "/api/v1/system/models/config"
const DISCOVER_URL = "/api/v1/system/models/discover"
const TEST_URL = "/api/v1/system/models/test-connection"
const CACHING_ROUTE = `/p/${PROJECT_ALPHA_ID}/settings?tab=caching`
const WAIT = { timeout: 3000 }

type Handler = (req: RecordedRequest) => Response | undefined
interface StubOptions {
  models?: ProjectModelsConfig; onModels?: Handler; onSystem?: Handler; onSettings?: Handler; onDiscover?: Handler; onTest?: Handler
  permissions?: readonly string[]; systemPermissions?: readonly string[]
}
function installModelsStub(options: StubOptions = {}) {
  return installWorkspaceStub(
    (req) => {
      if (req.url === SETTINGS_URL) return options.onSettings?.(req) ?? ok(settingsResolutionFixture({ projectId: PROJECT_ALPHA_ID }))
      if (req.url === MODELS_URL) return options.onModels?.(req) ?? ok(options.models ?? projectModelsFixture(PROJECT_ALPHA_ID))
      if (req.url === SYSTEM_URL) return options.onSystem?.(req) ?? ok(systemModelsFixture())
      if (req.url === DISCOVER_URL) return options.onDiscover?.(req) ?? ok(discoveryFixture([{ id: "rerank-v3.5", name: "Rerank v3.5" }], { capability: "rerank", provider_preset: "cohere" }))
      if (req.url === TEST_URL) return options.onTest?.(req) ?? ok(probeFixture({ capability: "rerank", dimensions: null, configured_dimensions: null, score: 0.77 }))
      return err(404, null)
    },
    { ...(options.permissions === undefined ? {} : { projectPermissions: options.permissions }), ...(options.systemPermissions === undefined ? {} : { systemPermissions: options.systemPermissions }) }
  )
}

const card = (name: "Reranking" | "Decisions") => within(screen.getByRole("region", { name: `${name} override` }))
const puts = (stub: { requests: RecordedRequest[] }, url = MODELS_URL) => stub.requests.filter((r) => r.method === "PUT" && r.url === url)
const pendingRegion = () => within(screen.getByRole("region", { name: "Unsaved model overrides" }))

async function renderCaching() {
  const user = userEvent.setup()
  renderInProject(<ProjectSettingsPage accountId="acc" />, PROJECT_ALPHA_ID, CACHING_ROUTE)
  await screen.findByRole("region", { name: "Reranking override" })
  await screen.findByRole("region", { name: "Decisions override" })
  return user
}

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe("ProjectModelsSection", () => {
  it("is read-only without settings.write, shows the inherited system models, and never loads the preset catalog", async () => {
    const stub = installModelsStub({ permissions: PROJECT_MEMBER_PERMISSIONS })
    await renderCaching()

    expect(screen.getByRole("heading", { level: 3, name: "Model overrides" })).toBeInTheDocument()
    expect(screen.getByText(/Embeddings stay system-managed to preserve vector-space consistency/)).toBeInTheDocument()
    expect(card("Reranking").getByText("System default")).toBeInTheDocument()
    expect(card("Reranking").getByText(/^Using system default:/)).toHaveTextContent("Using system default: Off")
    expect(card("Decisions").getByText(/^Using system default:/)).toHaveTextContent("Using system default: Heuristic")
    expect(screen.queryByRole("group", { name: "Reranking source" })).toBeNull()
    expect(stub.requests.some((r) => r.url === SYSTEM_URL)).toBe(false)
  })

  it("overrides the reranker with the shared picker and saves the exact payload with a write-only key, then syncs the page revision", async () => {
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {})
    const saved = projectModelsFixture(PROJECT_ALPHA_ID, {
      revision: 5,
      rerank: bindingFixture({ provider_preset: "cohere", backend: "cohere_v2", base_url: "https://api.cohere.com", model: "rerank-v3.5", api_key_configured: true, api_key_hint: "****cret" }),
    })
    const stub = installModelsStub({
      onModels: (req) => (req.method === "PUT" ? ok(saved) : undefined),
      onSettings: (req) => (req.method === "PUT" ? ok(settingsResolutionFixture({ projectId: PROJECT_ALPHA_ID, projectRevision: 6 })) : undefined),
    })
    const user = await renderCaching()

    await user.click(card("Reranking").getByRole("button", { name: "Custom model" }))
    expect(card("Reranking").getByText("Project override")).toBeInTheDocument()
    await user.click(card("Reranking").getByRole("radio", { name: /Bring your own key/ }))
    await user.click(card("Reranking").getByRole("button", { name: /Cohere/ }))
    const key = card("Reranking").getByLabelText(/^API key/)
    expect(key).toHaveAttribute("autocomplete", "off")
    expect(key).toHaveAttribute("data-1p-ignore")
    await user.type(key, "co-project-secret")
    await user.click(await card("Reranking").findByRole("radio", { name: /Rerank v3.5/ }, WAIT))
    expect(stub.requests.find((r) => r.url === DISCOVER_URL)?.body).toMatchObject({ capability: "rerank", project_id: PROJECT_ALPHA_ID })
    expect(pendingRegion().getByText("1 unsaved change")).toBeInTheDocument()

    await user.click(pendingRegion().getByRole("button", { name: "Save overrides" }))
    expect(await screen.findByText("Model overrides saved")).toBeInTheDocument()
    expect(puts(stub)[0]?.body).toEqual({
      expected_revision: 4,
      rerank: {
        enabled: true, deployment_mode: "cloud", provider_preset: "cohere", backend: "cohere_v2", base_url: "https://api.cohere.com", model: "rerank-v3.5",
        dimensions: null, timeout_ms: 5000, api_key: "co-project-secret",
      },
    })
    expect(card("Reranking").getByText("Stored in vault")).toBeInTheDocument()
    expect(leakedAnywhere("co-project-secret")).toEqual([])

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

  it("turns Decisions off for the project, then returns it to the system default", async () => {
    let current = projectModelsFixture(PROJECT_ALPHA_ID)
    const stub = installModelsStub({
      onModels: (req) => {
        if (req.method !== "PUT") return ok(current)
        const body = req.body as { decisions: unknown }
        current = projectModelsFixture(PROJECT_ALPHA_ID, { revision: current.revision + 1, decisions: body.decisions === null ? null : bindingFixture({ enabled: false, backend: "systemone_http" }) })
        return ok(current)
      },
    })
    const user = await renderCaching()

    await user.click(card("Decisions").getByRole("button", { name: "Off" }))
    expect(card("Decisions").getByText("Off for this project")).toBeInTheDocument()
    await user.click(pendingRegion().getByRole("button", { name: "Save overrides" }))
    await screen.findByText("Model overrides saved")
    // Straight from Inherit to Off writes a clean disabled binding, not a seeded provider or URL.
    expect(puts(stub)[0]?.body).toEqual({
      expected_revision: 4,
      decisions: { enabled: false, deployment_mode: "custom", provider_preset: "custom", backend: "none", base_url: null, model: null, dimensions: null, timeout_ms: 5000 },
    })

    await user.click(card("Decisions").getByRole("button", { name: "Inherit system" }))
    await user.click(pendingRegion().getByRole("button", { name: "Save overrides" }))
    await waitFor(() => expect(puts(stub)).toHaveLength(2))
    expect(puts(stub)[1]?.body).toEqual({ expected_revision: 5, decisions: null })
  })

  it("locks the key slot without credentials.manage_private", async () => {
    installModelsStub({ permissions: PROJECT_ADMIN_PERMISSIONS.filter((p) => p !== "credentials.manage_private") })
    const user = await renderCaching()

    await user.click(card("Reranking").getByRole("button", { name: "Custom model" }))
    const key = card("Reranking").getByLabelText(/^API key/)
    expect(key).toBeDisabled()
    expect(card("Reranking").getByText("Changing this key needs permission to manage private credentials")).toBeInTheDocument()
  })

  it("still offers a custom endpoint when the caller cannot read the system preset catalog", async () => {
    installModelsStub({ onSystem: () => err(403, { detail: "forbidden" }) })
    const user = await renderCaching()

    await user.click(card("Reranking").getByRole("button", { name: "Custom model" }))
    expect(card("Reranking").getByRole("radio", { name: /Custom endpoint/ })).toBeChecked()
    expect(card("Reranking").getByRole("radio", { name: /Bring your own key/ })).toBeDisabled()
    expect(card("Reranking").getByRole("group", { name: "Provider" })).toHaveTextContent("Custom endpoint")
  })

  it("lets a project admin without system.settings.read configure a custom Cohere v2 reranker without loading the system catalog", async () => {
    const stub = installModelsStub({
      systemPermissions: SYSTEM_ADMIN_PERMISSIONS.filter((p) => p !== "system.settings.read"),
      onModels: (req) => (req.method === "PUT" ? ok(projectModelsFixture(PROJECT_ALPHA_ID, { revision: 5 })) : undefined),
    })
    const user = await renderCaching()

    await user.click(card("Reranking").getByRole("button", { name: "Custom model" }))
    expect(card("Reranking").getByRole("radio", { name: /Custom endpoint/ })).toBeChecked()
    expect(card("Reranking").getByText("Enter an endpoint URL to list its models")).toBeInTheDocument()
    expect(card("Reranking").getByText("Enter a valid http or https URL without query or spaces")).toBeInTheDocument()
    expect(card("Reranking").queryByText(/Could not load models/)).toBeNull()

    const protocol = card("Reranking").getByRole("combobox", { name: "Protocol" })
    await user.click(protocol)
    await user.click(screen.getByRole("option", { name: "Cohere v2" }))
    expect(protocol).toHaveTextContent("Cohere v2")
    await user.type(card("Reranking").getByLabelText("Custom model ID"), "rerank-v3.5")
    await user.type(card("Reranking").getByLabelText("Endpoint URL"), "https://rerank.internal.example")
    expect(card("Reranking").queryByText("Enter a valid http or https URL without query or spaces")).toBeNull()
    expect(await card("Reranking").findByRole("radio", { name: /Rerank v3.5/ }, WAIT)).toBeChecked()
    // The typed id stays in the manual field even though the catalog lists it.
    expect(card("Reranking").getByLabelText("Custom model ID")).toHaveValue("rerank-v3.5")
    expect(stub.requests.filter((r) => r.url === DISCOVER_URL)).toHaveLength(1)

    await user.click(pendingRegion().getByRole("button", { name: "Save overrides" }))
    await screen.findByText("Model overrides saved")
    expect(puts(stub)[0]?.body).toEqual({
      expected_revision: 4,
      rerank: {
        enabled: true, deployment_mode: "custom", provider_preset: "custom", backend: "cohere_v2", base_url: "https://rerank.internal.example", model: "rerank-v3.5",
        dimensions: null, timeout_ms: 5000,
      },
    })
    expect(stub.requests.some((r) => r.url === SYSTEM_URL)).toBe(false)
  })

  it("asks for a reload on a stale revision", async () => {
    installModelsStub({ onModels: (req) => (req.method === "PUT" ? err(409, { detail: { code: "SETTINGS_CONFLICT", message: "stale" } }) : undefined) })
    const user = await renderCaching()

    await user.click(card("Decisions").getByRole("button", { name: "Off" }))
    await user.click(pendingRegion().getByRole("button", { name: "Save overrides" }))
    expect(await screen.findByText("Project settings changed since you opened them")).toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Reload overrides" })).toBeInTheDocument()
  })
})

describe("ProjectModelsSection secret hygiene", () => {
  const SECRET = "sk-or/v1+secret=key"
  const ENCODED = encodeURIComponent(SECRET)
  const overridden = projectModelsFixture(PROJECT_ALPHA_ID, {
    rerank: bindingFixture({ provider_preset: "cohere", backend: "cohere_v2", base_url: "https://api.cohere.com", model: "rerank-v3.5" }),
  })
  const typeKey = async (user: Awaited<ReturnType<typeof renderCaching>>) => user.type(card("Reranking").getByLabelText(/^API key/), SECRET)
  const expectNoLeak = (...values: string[]) => { for (const value of values) expect(document.body.textContent).not.toContain(value) }

  it("scrubs the typed key, literal and URL-encoded, from save errors", async () => {
    installModelsStub({ models: overridden, onModels: (req) => (req.method === "PUT" ? err(422, { detail: `upstream rejected ${SECRET} (sent as ${ENCODED})` }) : undefined) })
    const user = await renderCaching()
    await typeKey(user)
    await user.click(pendingRegion().getByRole("button", { name: "Save overrides" }))

    expect(await screen.findByText(/rejected \[redacted\] \(sent as \[redacted\]\)/)).toBeInTheDocument()
    expectNoLeak(SECRET, ENCODED)
  })

  it("scrubs the typed key from probe details, probe failures, and discovery errors", async () => {
    let probes = 0
    const stub = installModelsStub({
      models: overridden,
      onDiscover: (req) => ((req.body as { api_key?: string }).api_key ? ok(discoveryFixture([], { ok: false, status_code: 400, error: `rejected key ${SECRET}` })) : undefined),
      onTest: () => {
        probes += 1
        return probes === 1
          ? ok(probeFixture({ ok: false, capability: "rerank", dimensions: null, configured_dimensions: null, error: null, details: `401 for key ${SECRET}` }))
          : err(400, { detail: `bad header Bearer%20${ENCODED}` })
      },
    })
    const user = await renderCaching()
    await typeKey(user)
    expect(await card("Reranking").findByText("Rejected key [redacted]", {}, WAIT)).toBeInTheDocument()

    await user.click(card("Reranking").getByRole("button", { name: "Test reranking override" }))
    await user.click(card("Reranking").getByRole("button", { name: "Rerank documents" }))
    expect(await card("Reranking").findByText("401 for key [redacted]")).toBeInTheDocument()
    expect(stub.requests.find((r) => r.url === TEST_URL)?.body).toMatchObject({ capability: "rerank", backend: "cohere_v2", api_key: SECRET, project_id: PROJECT_ALPHA_ID })

    await user.click(card("Reranking").getByRole("button", { name: "Rerank documents" }))
    expect(await card("Reranking").findByText(/^bad header Bearer%20\[redacted\]$/i)).toBeInTheDocument()
    expectNoLeak(SECRET, ENCODED)
  })

  it("scrubs lowercase percent-encoded and slash-preserving secret variants", async () => {
    const lowerEncoded = ENCODED.toLowerCase()
    const slashPreserved = ENCODED.replace(/%2F/gi, "/")
    installModelsStub({ models: overridden, onModels: (req) => (req.method === "PUT" ? err(422, { detail: `err ${lowerEncoded} and ${slashPreserved}` }) : undefined) })
    const user = await renderCaching()
    await typeKey(user)
    await user.click(pendingRegion().getByRole("button", { name: "Save overrides" }))

    expect(await screen.findByText(/err \[redacted\] and \[redacted\]/i)).toBeInTheDocument()
    expectNoLeak(lowerEncoded, slashPreserved)
  })
})
