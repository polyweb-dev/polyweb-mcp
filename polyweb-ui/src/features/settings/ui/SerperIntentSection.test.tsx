import { afterEach, describe, expect, it, vi } from "vitest"
import { screen, waitFor, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { err, ok } from "@/test/fetchMock"
import type { RecordedRequest } from "@/test/fetchMock"
import { PROJECT_ADMIN_PERMISSIONS, PROJECT_ALPHA_ID } from "@/test/accessFixtures"
import { serperIntentConfigFixture, settingsResolutionFixture } from "@/test/settingsFixtures"
import { installWorkspaceStub, leakedAnywhere, renderInProject } from "@/test/workspaceHarness"
import { ProjectSettingsPage } from "./ProjectSettingsPage"

const SETTINGS_URL = `/api/v1/projects/${PROJECT_ALPHA_ID}/settings`
const INTENT_URL = `/api/v1/projects/${PROJECT_ALPHA_ID}/serper-intent/config`
const PROBE_URL = `/api/v1/projects/${PROJECT_ALPHA_ID}/serper-intent/test-connection`
const ROUTING_ENTRY = `/p/${PROJECT_ALPHA_ID}/settings?tab=routing`
const FAKE_INTENT_KEY = "sk-or-fake-intent-key-42"

interface StubOptions {
  config?: Record<string, unknown>
  permissions?: readonly string[]
  onPut?: (req: RecordedRequest) => Response
  onProbe?: (req: RecordedRequest) => Response
}

function installIntentStub(options: StubOptions = {}) {
  return installWorkspaceStub(
    (req) => {
      if (req.method === "GET" && req.url === SETTINGS_URL) return ok(settingsResolutionFixture({ projectId: PROJECT_ALPHA_ID }))
      if (req.method === "GET" && req.url === INTENT_URL) return ok(serperIntentConfigFixture(PROJECT_ALPHA_ID, options.config))
      if (req.method === "PUT" && req.url === INTENT_URL) {
        return options.onPut?.(req) ?? ok(serperIntentConfigFixture(PROJECT_ALPHA_ID, { ...options.config, revision: 5 }))
      }
      if (req.method === "POST" && req.url === PROBE_URL) return options.onProbe?.(req) ?? err(500, null)
      return err(404, null)
    },
    options.permissions === undefined ? {} : { projectPermissions: options.permissions }
  )
}

async function renderRouting(options: StubOptions = {}) {
  const stub = installIntentStub(options)
  const user = userEvent.setup()
  renderInProject(<ProjectSettingsPage accountId="acc" />, PROJECT_ALPHA_ID, ROUTING_ENTRY)
  await screen.findByRole("textbox", { name: "Endpoint URL" })
  return { stub, user }
}

const putBodies = (stub: { requests: RecordedRequest[] }) => stub.requests.filter((req) => req.method === "PUT").map((req) => req.body)

afterEach(() => vi.unstubAllGlobals())

describe("SerperIntentSection layout", () => {
  it("derives the preset from the endpoint and model and falls back to Custom on edit", async () => {
    const { user } = await renderRouting()
    expect(screen.getByText(/routed by a dedicated SystemOne model, separate from caching/)).toBeInTheDocument()
    const preset = screen.getByRole("combobox", { name: "Preset" })
    expect(preset).toHaveTextContent("OpenRouter — TypeSafe Jev 1.14")
    expect(screen.getByRole("textbox", { name: "Endpoint URL" })).toHaveAttribute("placeholder", "https://openrouter.ai")

    const model = screen.getByRole("textbox", { name: "Model ID" })
    await user.clear(model)
    await user.type(model, "openai/gpt-4o-mini")
    expect(preset).toHaveTextContent("Custom")
    expect(screen.getByRole("textbox", { name: "Endpoint URL" })).toBeEnabled()
  })

  it("fills endpoint and model from a preset without locking them", async () => {
    const { stub, user } = await renderRouting()
    await user.click(screen.getByRole("combobox", { name: "Preset" }))
    await user.click(screen.getByRole("option", { name: /TypeSafe Jev Latest/ }))
    expect(screen.getByRole("textbox", { name: "Endpoint URL" })).toHaveValue("https://openrouter.ai")
    expect(screen.getByRole("textbox", { name: "Model ID" })).toHaveValue("~typesafe/jev-latest")

    await user.click(screen.getByRole("combobox", { name: "Preset" }))
    await user.click(screen.getByRole("option", { name: /Local SystemOne HTTP/ }))
    expect(screen.getByRole("textbox", { name: "Endpoint URL" })).toHaveValue("http://localhost:8090")
    expect(screen.getByText(/Local SystemOne endpoints usually run keyless/)).toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "Save" }))
    await screen.findByText("Search intent routing saved")
    expect(putBodies(stub)).toEqual([{ expected_revision: 4, base_url: "http://localhost:8090" }])
  })

  it("hides the classifier fields while routing is off and saves the switch alone", async () => {
    const { stub, user } = await renderRouting()
    await user.clear(screen.getByRole("textbox", { name: "Endpoint URL" }))
    await user.type(screen.getByRole("textbox", { name: "Endpoint URL" }), "not a url")
    await user.click(screen.getByRole("switch", { name: "Enable search intent routing" }))
    expect(screen.queryByRole("textbox", { name: "Endpoint URL" })).toBeNull()
    expect(screen.queryByRole("button", { name: "Test connection" })).toBeNull()
    expect(screen.getByText("Searches without a search type run as plain web search")).toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "Save" }))
    await screen.findByText("Search intent routing saved")
    expect(putBodies(stub)).toEqual([{ expected_revision: 4, enabled: false }])
  })
})

describe("SerperIntentSection validation", () => {
  it("rejects a URL with a query and out-of-range numbers before any write or probe", async () => {
    const { stub, user } = await renderRouting()
    const url = screen.getByRole("textbox", { name: "Endpoint URL" })
    await user.type(url, "https://openrouter.ai/api?x=1")
    expect(url).toHaveAttribute("aria-invalid", "true")
    expect(screen.getByText("Enter an http or https URL without spaces, a query or a fragment")).toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Test connection" })).toBeDisabled()

    const confidence = screen.getByRole("spinbutton", { name: "Minimum confidence" })
    await user.clear(confidence)
    await user.type(confidence, "1.5")
    expect(screen.getByText("Enter a number from 0 to 1")).toBeInTheDocument()
    const timeout = screen.getByRole("spinbutton", { name: "Classifier timeout" })
    await user.clear(timeout)
    await user.type(timeout, "50")
    expect(screen.getByText("Enter a whole number from 100 to 5,000")).toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "Save" }))
    expect(screen.getByText("Fix the highlighted fields before saving")).toBeInTheDocument()
    expect(putBodies(stub)).toHaveLength(0)
    expect(stub.requestsTo(PROBE_URL)).toHaveLength(0)
  })

  it("Discard restores the stored values without a write", async () => {
    const { stub, user } = await renderRouting()
    const timeout = screen.getByRole("spinbutton", { name: "Classifier timeout" })
    await user.clear(timeout)
    await user.type(timeout, "1200")
    await user.click(screen.getByRole("button", { name: "Discard" }))
    expect(screen.getByRole("spinbutton", { name: "Classifier timeout" })).toHaveValue(800)
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled()
    expect(putBodies(stub)).toHaveLength(0)
  })
})

describe("SerperIntentSection vault key", () => {
  it("is write-only: sends a new key once and never shows it again", async () => {
    const { stub, user } = await renderRouting({
      onPut: () => ok(serperIntentConfigFixture(PROJECT_ALPHA_ID, { revision: 5, api_key_configured: true })),
    })
    const key = screen.getByLabelText(/API key/)
    expect(key).toHaveAttribute("type", "password")
    expect(key).toHaveAttribute("autocomplete", "off")
    expect(key).toHaveAttribute("data-lpignore", "true")
    expect(key).toHaveAttribute("data-1p-ignore")
    expect(screen.getByText(/Cloud endpoints such as OpenRouter need a key/)).toBeInTheDocument()

    await user.type(key, FAKE_INTENT_KEY)
    await user.click(screen.getByRole("button", { name: "Save" }))
    await screen.findByText("Search intent routing saved")

    expect(putBodies(stub)).toEqual([{ expected_revision: 4, api_key: FAKE_INTENT_KEY }])
    expect(screen.getByText("Stored in vault")).toBeInTheDocument()
    expect(screen.getByLabelText(/API key/)).toHaveValue("")
    expect(leakedAnywhere(FAKE_INTENT_KEY)).toEqual([])
  })

  it("clears a stored key on save and flags an endpoint move that would drop it", async () => {
    const { stub, user } = await renderRouting({ config: { api_key_configured: true } })
    expect(screen.getByText("Stored in vault")).toBeInTheDocument()

    const url = screen.getByRole("textbox", { name: "Endpoint URL" })
    await user.type(url, "https://intent.example.com")
    expect(screen.getByText("Will clear on save")).toBeInTheDocument()
    expect(screen.getByText("A different endpoint host clears the stored key unless you enter a new one")).toBeInTheDocument()
    await user.clear(url)
    expect(screen.getByText("Stored in vault")).toBeInTheDocument()

    await user.click(screen.getByRole("checkbox", { name: "Clear stored key on save" }))
    expect(screen.getByText("Will clear on save")).toBeInTheDocument()
    expect(screen.getByLabelText(/API key/)).toBeDisabled()
    await user.click(screen.getByRole("button", { name: "Save" }))
    await screen.findByText("Search intent routing saved")
    expect(putBodies(stub)).toEqual([{ expected_revision: 4, clear_api_key: true }])
  })

  it("shows an inherited system key for the system endpoint", async () => {
    await renderRouting({ config: { system_api_key_configured: true } })
    expect(screen.getByText("System key available")).toBeInTheDocument()
  })

  it("locks the key for settings.write without credentials.manage_private, matching the backend guard", async () => {
    const permissions = PROJECT_ADMIN_PERMISSIONS.filter((permission) => permission !== "credentials.manage_private")
    const { stub, user } = await renderRouting({ config: { api_key_configured: true }, permissions })
    expect(screen.getByLabelText(/API key/)).toBeDisabled()
    expect(screen.getByRole("checkbox", { name: "Clear stored key on save" })).toBeDisabled()
    expect(screen.getByText("Changing this key needs permission to manage private credentials")).toBeInTheDocument()

    const timeout = screen.getByRole("spinbutton", { name: "Classifier timeout" })
    await user.clear(timeout)
    await user.type(timeout, "1000")
    await user.click(screen.getByRole("button", { name: "Save" }))
    await screen.findByText("Search intent routing saved")
    expect(putBodies(stub)).toEqual([{ expected_revision: 4, timeout_ms: 1000 }])
  })
})

describe("SerperIntentSection probe and conflicts", () => {
  it("probes the unsaved values and shows latency and the chosen vertical", async () => {
    const { stub, user } = await renderRouting({
      onProbe: () => ok({ ok: true, latency_ms: 412.4, detail: "Classifier ready (selected news, confidence 0.92)", selected_search_type: "news", confidence: 0.92, model: "typesafe/jev-1.14", tested_at: "2026-12-15T10:00:00Z" }),
    })
    await user.type(screen.getByLabelText(/API key/), FAKE_INTENT_KEY)
    await user.click(screen.getByRole("button", { name: "Test connection" }))

    const badge = (await screen.findByText("Reachable")).closest<HTMLElement>("[role=status]")
    if (badge === null) throw new Error("probe badge is not a status")
    expect(within(badge).getByText("412 ms")).toBeInTheDocument()
    expect(within(badge).getByText("news 92%")).toBeInTheDocument()
    expect(stub.requestsTo(PROBE_URL)[0]?.body).toEqual({
      base_url: "https://openrouter.ai",
      model: "typesafe/jev-1.14",
      min_confidence: 0.7,
      timeout_ms: 800,
      api_key: FAKE_INTENT_KEY,
    })
  })

  it("shows a sanitized failure and drops it on the next edit", async () => {
    const { user } = await renderRouting({
      onProbe: () => ok({ ok: false, latency_ms: 31, detail: "Classifier probe failed (http_error)", selected_search_type: null, confidence: null, model: null, tested_at: "2026-12-15T10:00:00Z" }),
    })
    await user.click(screen.getByRole("button", { name: "Test connection" }))
    const alert = await screen.findByRole("alert")
    expect(within(alert).getByText("Failed")).toBeInTheDocument()
    expect(within(alert).getByText("Classifier probe failed (http_error)")).toBeInTheDocument()

    await user.type(screen.getByRole("textbox", { name: "Model ID" }), "x")
    expect(screen.queryByText("Classifier probe failed (http_error)")).toBeNull()
  })

  it("asks for a reload on a stale revision and reloads the stored values", async () => {
    const { stub, user } = await renderRouting({ onPut: () => err(409, { detail: { code: "SETTINGS_REVISION_CONFLICT", message: "stale" } }) })
    const timeout = screen.getByRole("spinbutton", { name: "Classifier timeout" })
    await user.clear(timeout)
    await user.type(timeout, "1500")
    await user.click(screen.getByRole("button", { name: "Save" }))

    expect(await screen.findByText("Settings changed since you opened them")).toBeInTheDocument()
    expect(screen.getByRole("spinbutton", { name: "Classifier timeout" })).toHaveValue(1500)
    await user.click(screen.getByRole("button", { name: "Reload settings" }))
    await waitFor(() => expect(stub.requestsTo(INTENT_URL).filter((req) => req.method === "GET")).toHaveLength(2))
    await waitFor(() => expect(screen.getByRole("spinbutton", { name: "Classifier timeout" })).toHaveValue(800))
    expect(screen.queryByText("Settings changed since you opened them")).toBeNull()
  })
})
