import { afterEach, describe, expect, it, vi } from "vitest"
import { screen, waitFor, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { useLocation } from "react-router"
import { err, ok } from "@/test/fetchMock"
import type { RecordedRequest } from "@/test/fetchMock"
import { PROJECT_ALPHA_ID, PROJECT_MEMBER_PERMISSIONS } from "@/test/accessFixtures"
import { settingsResolutionFixture } from "@/test/settingsFixtures"
import { installWorkspaceStub, renderInProject } from "@/test/workspaceHarness"
import { ProjectSettingsPage } from "./ProjectSettingsPage"

const SETTINGS_URL = `/api/v1/projects/${PROJECT_ALPHA_ID}/settings`

const SEEDS = {
  "routing.max_attempts": { value: 5, systemDefault: 3, override: 5 },
  "trace.retention_days": { value: 90, systemDefault: null, override: 120, provenance: "system_constrained" as const, limit: 90, constraintApplied: true },
}

function installSettingsStub(options: { permissions?: readonly string[]; onPut?: (req: RecordedRequest) => Response } = {}) {
  return installWorkspaceStub(
    (req) => {
      if (req.method === "GET" && req.url === SETTINGS_URL) {
        return ok(settingsResolutionFixture({ projectId: PROJECT_ALPHA_ID, seeds: SEEDS }))
      }
      if (req.method === "PUT" && req.url === SETTINGS_URL) {
        return options.onPut?.(req) ?? ok(settingsResolutionFixture({ projectId: PROJECT_ALPHA_ID, projectRevision: 5 }))
      }
      return err(404, null)
    },
    options.permissions === undefined ? {} : { projectPermissions: options.permissions }
  )
}

afterEach(() => vi.unstubAllGlobals())

describe("ProjectSettingsPage view", () => {
  it("shows only the applied Trace policy section, with a hint only on overridden rows", async () => {
    installSettingsStub()
    renderInProject(<ProjectSettingsPage accountId="acc" />)
    expect(await screen.findByRole("heading", { name: "General" })).toBeInTheDocument()
    expect(await screen.findByRole("heading", { level: 3, name: "Trace policy" })).toBeInTheDocument()
    const retention = screen.getByTestId("settings-field-trace.retention_days")
    expect(within(retention).getByText("The system can delete traces after this limit")).toBeInTheDocument()
    expect(within(retention).getByText("Your override exceeds the system limit. The system limit applies")).toBeInTheDocument()
    expect(within(screen.getByTestId("settings-field-trace.detail")).queryByText(/System default/)).toBeNull()
    expect(screen.queryByText(/System default/)).toBeNull()
    expect(screen.queryByTestId("settings-field-system.max_trace_retention_days")).toBeNull()
  })

  it("hides the unimplemented routing and execution settings that calls do not use", async () => {
    installSettingsStub()
    renderInProject(<ProjectSettingsPage accountId="acc" />)
    await screen.findByTestId("settings-field-trace.retention_days")
    for (const name of ["Routing", "Execution"]) {
      expect(screen.queryByRole("heading", { level: 3, name })).toBeNull()
    }
    expect(screen.queryByTestId("settings-field-routing.max_attempts")).toBeNull()
    expect(screen.queryByTestId("settings-field-execution.cache_enabled")).toBeNull()
    expect(screen.queryByTestId("settings-field-execution.default_timeout_seconds")).toBeNull()
    expect(screen.queryByTestId("settings-field-execution.max_fanout_concurrency")).toBeNull()
    expect(screen.queryByTestId("settings-field-execution.cache_ttl_seconds")).toBeNull()
    expect(screen.queryByText("Not applied yet")).toBeNull()
  })

  it("shows the experimental Search intent routing section with its four Serper fields", async () => {
    installSettingsStub()
    renderInProject(<ProjectSettingsPage accountId="acc" />)
    expect(await screen.findByRole("heading", { level: 3, name: "Search intent routing" })).toBeInTheDocument()
    expect(screen.getByText("Experimental")).toBeInTheDocument()
    expect(
      screen.getByText(
        "Routes Serper.dev searches without an explicit search type to the matching Google vertical (news, images, scholar, patents, places, maps, shopping, videos) using a dedicated SystemOne model, separate from caching."
      )
    ).toBeInTheDocument()
    expect(
      screen.getByText("Classify Serper queries without an explicit search type into Google verticals")
    ).toBeInTheDocument()
    expect(screen.getByTestId("settings-field-execution.serper_intent_routing_enabled")).toBeInTheDocument()
    expect(screen.getByTestId("settings-field-execution.serper_intent_model")).toBeInTheDocument()
    expect(screen.getByTestId("settings-field-execution.serper_intent_min_confidence")).toBeInTheDocument()
    expect(screen.getByTestId("settings-field-execution.serper_intent_timeout_ms")).toBeInTheDocument()
    expect(screen.getByRole("combobox", { name: "SystemOne model" })).toHaveTextContent("TypeSafe Jev 1.14 (default)")
  })

  it("shows the payload choice and the retention ceiling", async () => {
    installSettingsStub()
    const user = userEvent.setup()
    renderInProject(<ProjectSettingsPage accountId="acc" />)
    await screen.findByTestId("settings-field-trace.detail")
    expect(screen.queryByTestId("trace-policy-summary")).toBeNull()
    expect(screen.queryByText(/New traces:/)).toBeNull()
    await user.click(screen.getByRole("combobox", { name: "Payload detail" }))
    expect(screen.getByRole("option", { name: "Full requests" })).toBeInTheDocument()
    await user.keyboard("{Escape}")
    const days = screen.getByRole("spinbutton", { name: "Days" })
    await user.clear(days)
    await user.type(days, "91")
    expect(days).toHaveAttribute("aria-invalid", "true")
    expect(screen.getByText("Enter a whole number from 1 to 90")).toBeInTheDocument()
  })

  it("shows secret removal help without sampling or redaction controls", async () => {
    installSettingsStub()
    renderInProject(<ProjectSettingsPage accountId="acc" />)
    expect(await screen.findByText(/API keys, auth headers, cookies, passwords and tokens/)).toBeInTheDocument()
    expect(screen.queryByText("Sampling rate")).toBeNull()
    expect(screen.queryByText("Redaction")).toBeNull()
  })

  it("starts with full requests and keeps every trace by default", async () => {
    installWorkspaceStub((req) =>
      req.url === SETTINGS_URL ? ok(settingsResolutionFixture({ projectId: PROJECT_ALPHA_ID })) : err(404, null)
    )
    const user = userEvent.setup()
    renderInProject(<ProjectSettingsPage accountId="acc" />)
    expect(await screen.findByText("Traces stay until you delete them")).toBeInTheDocument()
    expect(screen.getByRole("switch", { name: "Delete old traces" })).not.toBeChecked()
    await user.click(screen.getByRole("switch", { name: "Delete old traces" }))
    expect(screen.getByText("after")).toBeInTheDocument()
    expect(screen.getByRole("spinbutton", { name: "Days" })).toHaveValue(30)
  })

  it("shows a neutral note for an explicit metadata ceiling", async () => {
    installWorkspaceStub((req) =>
      req.url === SETTINGS_URL
        ? ok(settingsResolutionFixture({ projectId: PROJECT_ALPHA_ID, seeds: { "trace.detail": { value: "metadata", limit: "metadata" } } }))
        : err(404, null)
    )
    renderInProject(<ProjectSettingsPage accountId="acc" />)
    expect(await screen.findByText("The system limit is metadata only")).toBeInTheDocument()
    expect(screen.queryByRole("combobox", { name: "Payload detail" })).toBeNull()
  })

  it("is read-only without settings.write", async () => {
    installSettingsStub({ permissions: PROJECT_MEMBER_PERMISSIONS })
    renderInProject(<ProjectSettingsPage accountId="acc" />)
    expect(await screen.findByText("Ask a project admin to change this")).toBeInTheDocument()
    await screen.findByTestId("settings-field-trace.retention_days")
    expect(screen.queryByRole("button", { name: "Save changes" })).toBeNull()
    expect(screen.queryByRole("button", { name: /^Reset / })).toBeNull()
    expect(screen.queryByRole("spinbutton")).toBeNull()
    expect(screen.queryByRole("combobox")).toBeNull()
    expect(screen.queryByRole("switch")).toBeNull()
    expect(screen.queryByRole("textbox")).toBeNull()
    expect(screen.queryByRole("button", { name: "Copy from another project" })).toBeNull()
    expect(within(screen.getByTestId("settings-field-trace.retention_days")).getByText("90")).toBeInTheDocument()
    expect(
      within(screen.getByTestId("settings-field-execution.serper_intent_model")).getByText("typesafe/jev-1.14")
    ).toBeInTheDocument()
    expect(
      within(screen.getByTestId("settings-field-execution.serper_intent_timeout_ms")).getByText("800 ms")
    ).toBeInTheDocument()
  })

  it("shows Set by system for a field without override", async () => {
    installWorkspaceStub((req) =>
      req.url === SETTINGS_URL
        ? ok(settingsResolutionFixture({ projectId: PROJECT_ALPHA_ID, seeds: { "trace.retention_days": { value: 30, overrideAllowed: false } } }))
        : err(404, null)
    )
    renderInProject(<ProjectSettingsPage accountId="acc" />)
    const row = await screen.findByTestId("settings-field-trace.retention_days")
    expect(within(row).getByText("30")).toBeInTheDocument()
    expect(within(row).queryByRole("spinbutton")).toBeNull()
  })
})

describe("ProjectSettingsPage editing", () => {
  it("shows one save bar only once something changed and sends only the changed fields", async () => {
    const stub = installSettingsStub()
    const user = userEvent.setup()
    renderInProject(<ProjectSettingsPage accountId="acc" />)
    const retention = await screen.findByRole("spinbutton", { name: "Days" })
    expect(screen.queryByRole("button", { name: "Save changes" })).toBeNull()
    await user.clear(retention)
    await user.type(retention, "60")
    await user.click(screen.getByRole("combobox", { name: "Payload detail" }))
    await user.keyboard("{Escape}")
    expect(screen.getByText("1 unsaved change")).toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Save changes" }))
    expect(await screen.findByText("Settings saved")).toBeInTheDocument()
    const put = stub.requests.find((req) => req.method === "PUT")
    expect(put?.body).toEqual({ expected_revision: 4, trace: { retention_days: 60 } })
    expect(screen.queryByRole("button", { name: "Save changes" })).toBeNull()
  })

  it("shows the allowed range under an invalid number and refuses to save it", async () => {
    const stub = installSettingsStub()
    const user = userEvent.setup()
    renderInProject(<ProjectSettingsPage accountId="acc" />)
    const retention = await screen.findByRole("spinbutton", { name: "Days" })
    await user.clear(retention)
    await user.type(retention, "400")
    expect(screen.getByText("Enter a whole number from 1 to 90")).toBeInTheDocument()
    expect(retention).toHaveAttribute("aria-invalid", "true")
    expect(screen.getByText("1 field to fix")).toBeInTheDocument()
    const save = screen.getByRole("button", { name: "Save changes" })
    expect(save).toBeEnabled()
    await user.click(save)
    expect(screen.getByText("Fix the highlighted fields before saving")).toBeInTheDocument()
    expect(stub.requests.filter((req) => req.method === "PUT")).toHaveLength(0)
    await user.click(screen.getByRole("button", { name: "Discard" }))
    expect(screen.queryByText("Enter a whole number from 1 to 90")).toBeNull()
    expect(screen.queryByRole("button", { name: "Save changes" })).toBeNull()
  })

  it("stores the selected metadata detail", async () => {
    const stub = installSettingsStub()
    const user = userEvent.setup()
    renderInProject(<ProjectSettingsPage accountId="acc" />)
    await user.click(await screen.findByRole("combobox", { name: "Payload detail" }))
    await user.click(screen.getByRole("option", { name: "Metadata only" }))
    await user.click(screen.getByRole("button", { name: "Save changes" }))
    await screen.findByText("Settings saved")
    expect(stub.requests.find((req) => req.method === "PUT")?.body).toEqual({ expected_revision: 4, trace: { detail: "metadata" } })
  })

  it("turning retention off sends null", async () => {
    const stub = installSettingsStub()
    const user = userEvent.setup()
    renderInProject(<ProjectSettingsPage accountId="acc" />)
    const toggle = await screen.findByRole("switch", { name: "Delete old traces" })
    await user.click(toggle)
    expect(screen.getByText("Traces stay until you delete them")).toBeInTheDocument()
    expect(screen.getByText("1 unsaved change")).toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Save changes" }))
    await screen.findByText("Settings saved")
    expect(stub.requests.find((req) => req.method === "PUT")?.body).toEqual({ expected_revision: 4, trace: { retention_days: null } })
  })

  it("Discard drops the draft without a write", async () => {
    const stub = installSettingsStub()
    const user = userEvent.setup()
    renderInProject(<ProjectSettingsPage accountId="acc" />)
    const retention = await screen.findByRole("spinbutton", { name: "Days" })
    await user.clear(retention)
    await user.type(retention, "60")
    await user.click(screen.getByRole("button", { name: "Discard" }))
    expect(screen.queryByRole("button", { name: "Save changes" })).toBeNull()
    expect(screen.getByRole("spinbutton", { name: "Days" })).toHaveValue(90)
    expect(stub.requests.filter((req) => req.method === "PUT")).toHaveLength(0)
  })

  it("asks for a reload on a stale revision", async () => {
    const stub = installSettingsStub({ onPut: () => err(409, { detail: { code: "SETTINGS_REVISION_CONFLICT", message: "stale" } }) })
    const user = userEvent.setup()
    renderInProject(<ProjectSettingsPage accountId="acc" />)
    const retention = await screen.findByRole("spinbutton", { name: "Days" })
    await user.clear(retention)
    await user.type(retention, "60")
    await user.click(screen.getByRole("button", { name: "Save changes" }))
    expect(await screen.findByText("Settings changed since you opened them")).toBeInTheDocument()
    const gets = stub.requestsTo(SETTINGS_URL).filter((req) => req.method === "GET").length
    await user.click(screen.getByRole("button", { name: "Reload settings" }))
    await waitFor(() => expect(stub.requestsTo(SETTINGS_URL).filter((req) => req.method === "GET").length).toBe(gets + 1))
    await waitFor(() => expect(screen.queryByText("Settings changed since you opened them")).toBeNull())
  })

  it("offers Copy from another project with settings.copy and settings.write", async () => {
    installSettingsStub()
    const user = userEvent.setup()
    renderInProject(<ProjectSettingsPage accountId="acc" />)
    const copy = await screen.findByRole("button", { name: "Copy from another project" })
    expect(copy).toHaveClass("h-6")
    expect(copy).not.toHaveClass("bg-primary")
    await user.click(copy)
    expect(await screen.findByRole("dialog", { name: "Copy settings" })).toBeInTheDocument()
  })
})

function LocationSearch() {
  const { search } = useLocation()
  return <output data-testid="location-search">{search}</output>
}

const CACHING_ROUTE = `/p/${PROJECT_ALPHA_ID}/settings?tab=caching`

describe("ProjectSettingsPage caching tab", () => {
  afterEach(() => vi.restoreAllMocks())

  it("preserves Trace policy as default, switches via ?tab=caching, and discloses Category lifetimes", async () => {
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {})
    installSettingsStub()
    const user = userEvent.setup()
    renderInProject(<><ProjectSettingsPage accountId="acc" /><LocationSearch /></>, PROJECT_ALPHA_ID, `/p/${PROJECT_ALPHA_ID}/settings`)
    expect(await screen.findByRole("heading", { level: 3, name: "Trace policy" })).toBeInTheDocument()
    expect(screen.getByRole("tab", { name: "Trace policy" })).toHaveAttribute("aria-selected", "true")
    expect(screen.queryByTestId("settings-field-execution.cache_enabled")).toBeNull()

    await user.click(screen.getByRole("tab", { name: "Caching" }))
    expect(screen.getByRole("tab", { name: "Caching" })).toHaveAttribute("aria-selected", "true")
    expect(screen.getByTestId("location-search")).toHaveTextContent("?tab=caching")
    expect(screen.getByRole("heading", { level: 3, name: "Cache policy" })).toBeInTheDocument()
    expect(screen.getByTestId("settings-field-execution.cache_scope")).toBeInTheDocument()
    expect(screen.queryByTestId("settings-field-execution.cache_ttl_dynamic_seconds")).toBeNull()
    expect(screen.queryByRole("table")).toBeNull()

    await user.click(screen.getByRole("button", { name: "Category lifetimes" }))
    expect(screen.getByRole("spinbutton", { name: "Dynamic query lifetime (seconds)" })).toHaveValue(180)
    expect(screen.getByRole("spinbutton", { name: "Evergreen query lifetime (seconds)" })).toHaveValue(604800)

    await user.click(screen.getByRole("tab", { name: "Trace policy" }))
    expect(screen.getByTestId("location-search")).toBeEmptyDOMElement()
    expect(errorSpy).not.toHaveBeenCalled()
  })

  it("reveals semantic thresholds conditionally and enforces threshold ordering", async () => {
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {})
    const stub = installSettingsStub()
    const user = userEvent.setup()
    renderInProject(<ProjectSettingsPage accountId="acc" />, PROJECT_ALPHA_ID, CACHING_ROUTE)
    const semantic = await screen.findByRole("switch", { name: "Semantic and hybrid matching" })
    expect(screen.queryByRole("spinbutton", { name: "Similarity threshold" })).toBeNull()

    await user.click(semantic)
    const similarity = screen.getByRole("spinbutton", { name: "Similarity threshold" })
    const fastAccept = screen.getByRole("spinbutton", { name: "Fast-accept threshold" })
    expect(screen.getByRole("spinbutton", { name: "Reranker threshold" })).toHaveValue(0.9)

    await user.clear(fastAccept)
    await user.type(fastAccept, "0.82")
    expect(fastAccept).toHaveAttribute("aria-invalid", "true")
    expect(screen.getByText("Must be at least the similarity threshold (0.86)")).toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Save changes" }))
    expect(stub.requests.filter((req) => req.method === "PUT")).toHaveLength(0)

    await user.clear(similarity)
    await user.type(similarity, "0.8")
    expect(fastAccept).not.toHaveAttribute("aria-invalid", "true")

    await user.click(screen.getByRole("switch", { name: "Verify gray-zone matches" }))
    expect(screen.queryByRole("spinbutton", { name: "Reranker threshold" })).toBeNull()

    await user.click(screen.getByRole("switch", { name: "Cache" }))
    expect(screen.queryByTestId("settings-field-execution.cache_scope")).toBeNull()
    expect(screen.queryByRole("heading", { level: 3, name: "Semantic matching" })).toBeNull()
    expect(errorSpy).not.toHaveBeenCalled()
  })

  it("uses one SettingsSaveBar for dirty tracking, Discard, Reset, and PUT payload", async () => {
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {})
    const customSeeds = {
      "execution.cache_scope": { value: "project_private_write", systemDefault: "project_private_write", limit: "project_private_write" },
      "execution.cache_ttl_seconds": { value: 600, systemDefault: 300, override: 600 },
    }
    const stub = installWorkspaceStub((req) => {
      if (req.method === "GET" && req.url === SETTINGS_URL) {
        return ok(settingsResolutionFixture({ projectId: PROJECT_ALPHA_ID, seeds: customSeeds }))
      }
      if (req.method === "PUT" && req.url === SETTINGS_URL) {
        return ok(settingsResolutionFixture({ projectId: PROJECT_ALPHA_ID, projectRevision: 5 }))
      }
      return err(404, null)
    })
    const user = userEvent.setup()
    renderInProject(<ProjectSettingsPage accountId="acc" />, PROJECT_ALPHA_ID, CACHING_ROUTE)

    const scope = await screen.findByRole("combobox", { name: "Cache scope" })
    expect(scope).toHaveTextContent("Shared read, private write")
    expect(scope).not.toHaveTextContent("Reads account cache")
    await user.click(scope)
    expect(screen.getByRole("option", { name: /^Account shared/ })).toHaveAttribute("aria-disabled", "true")
    await user.click(screen.getByRole("option", { name: /^Project only/ }))
    expect(screen.getAllByRole("region", { name: "Unsaved changes" })).toHaveLength(1)

    await user.click(scope)
    await user.click(screen.getByRole("option", { name: /^Shared read, private write/ }))
    expect(screen.queryByRole("region", { name: "Unsaved changes" })).toBeNull()

    const ttl = screen.getByRole("spinbutton", { name: "Cache lifetime (seconds)" })
    await user.clear(ttl)
    await user.type(ttl, "450")
    await user.click(screen.getByRole("button", { name: "Discard" }))
    expect(screen.getByRole("spinbutton", { name: "Cache lifetime (seconds)" })).toHaveValue(600)
    expect(stub.requests.filter((req) => req.method === "PUT")).toHaveLength(0)

    await user.click(screen.getByRole("button", { name: "Reset Cache lifetime (seconds)" }))
    await user.click(screen.getByRole("combobox", { name: "Cache scope" }))
    await user.click(screen.getByRole("option", { name: /^Project only/ }))
    await user.click(screen.getByRole("button", { name: "Save changes" }))
    expect(await screen.findByText("Settings saved")).toBeInTheDocument()
    expect(stub.requests.find((req) => req.method === "PUT")?.body).toEqual({
      expected_revision: 4,
      execution: { cache_ttl_seconds: null, cache_scope: "project" },
    })
    expect(errorSpy).not.toHaveBeenCalled()
  })

  it("recovers from 409 conflict and resets DOM inputs to freshly loaded values", async () => {
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {})
    let getCount = 0
    installWorkspaceStub((req) => {
      if (req.method === "GET" && req.url === SETTINGS_URL) {
        getCount += 1
        const ttl = getCount === 1 ? 300 : 900
        return ok(settingsResolutionFixture({ projectId: PROJECT_ALPHA_ID, projectRevision: getCount === 1 ? 4 : 6, seeds: { "execution.cache_ttl_seconds": { value: ttl } } }))
      }
      if (req.method === "PUT" && req.url === SETTINGS_URL) {
        return err(409, { detail: { code: "SETTINGS_REVISION_CONFLICT", message: "stale" } })
      }
      return err(404, null)
    })
    const user = userEvent.setup()
    renderInProject(<ProjectSettingsPage accountId="acc" />, PROJECT_ALPHA_ID, CACHING_ROUTE)

    const ttl = await screen.findByRole("spinbutton", { name: "Cache lifetime (seconds)" })
    await user.clear(ttl)
    await user.type(ttl, "450")
    await user.click(screen.getByRole("button", { name: "Save changes" }))
    expect(await screen.findByText("Settings changed since you opened them")).toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "Reload settings" }))
    await waitFor(() => expect(screen.getByRole("spinbutton", { name: "Cache lifetime (seconds)" })).toHaveValue(900))
    expect(screen.queryByText("Settings changed since you opened them")).toBeNull()
    expect(screen.queryByRole("region", { name: "Unsaved changes" })).toBeNull()
    expect(errorSpy).not.toHaveBeenCalled()
  })

  it("renders Caching tab read-only for member with human labels and zero write controls", async () => {
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {})
    installWorkspaceStub(
      (req) =>
        req.method === "GET" && req.url === SETTINGS_URL
          ? ok(
              settingsResolutionFixture({
                projectId: PROJECT_ALPHA_ID,
                seeds: {
                  "execution.cache_scope": { value: "project_private_write" },
                  "execution.cache_semantic_enabled": { value: true },
                },
              })
            )
          : err(404, null),
      { projectPermissions: PROJECT_MEMBER_PERMISSIONS }
    )
    const user = userEvent.setup()
    renderInProject(<ProjectSettingsPage accountId="acc" />, PROJECT_ALPHA_ID, CACHING_ROUTE)
    expect(await screen.findByText("Shared read, private write")).toBeInTheDocument()
    expect(screen.getByText("Ask a project admin to change this")).toBeInTheDocument()
    expect(within(screen.getByTestId("settings-field-execution.cache_ttl_seconds")).getByText("5 min (300 s)")).toBeInTheDocument()
    expect(within(screen.getByTestId("settings-field-execution.cache_similarity_threshold")).getByText("0.86")).toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Category lifetimes" }))
    expect(within(screen.getByTestId("settings-field-execution.cache_ttl_evergreen_seconds")).getByText("7 days (604800 s)")).toBeInTheDocument()
    expect(document.body.textContent).not.toContain("project_private_write")
    expect(screen.queryByRole("switch")).toBeNull()
    expect(screen.queryByRole("combobox")).toBeNull()
    expect(screen.queryByRole("spinbutton")).toBeNull()
    expect(screen.queryByRole("button", { name: "Save changes" })).toBeNull()
    expect(screen.queryByRole("button", { name: /^Reset / })).toBeNull()
    expect(screen.queryByRole("region", { name: "Unsaved changes" })).toBeNull()
    expect(errorSpy).not.toHaveBeenCalled()
  })
})

describe("ProjectSettingsPage search intent routing", () => {
  it("enables routing, switches SystemOne preset, and updates confidence and timeout in one save", async () => {
    const stub = installSettingsStub()
    const user = userEvent.setup()
    renderInProject(<ProjectSettingsPage accountId="acc" />)

    const toggle = await screen.findByRole("switch", { name: "Enable search intent routing" })
    expect(toggle).not.toBeChecked()
    await user.click(toggle)

    await user.click(screen.getByRole("combobox", { name: "SystemOne model" }))
    await user.click(screen.getByRole("option", { name: /TypeSafe Jev Latest/ }))

    const confidence = screen.getByRole("spinbutton", { name: "Minimum confidence" })
    await user.clear(confidence)
    await user.type(confidence, "0.85")

    const timeout = screen.getByRole("spinbutton", { name: "Classifier timeout" })
    await user.clear(timeout)
    await user.type(timeout, "1200")

    expect(screen.getByText("4 unsaved changes")).toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Save changes" }))
    await screen.findByText("Settings saved")

    expect(stub.requests.find((req) => req.method === "PUT")?.body).toEqual({
      expected_revision: 4,
      execution: {
        serper_intent_routing_enabled: true,
        serper_intent_model: "~typesafe/jev-latest",
        serper_intent_min_confidence: 0.85,
        serper_intent_timeout_ms: 1200,
      },
    })
  })

  it("supports custom SystemOne model IDs and blocks saving an empty model ID", async () => {
    const stub = installSettingsStub()
    const user = userEvent.setup()
    renderInProject(<ProjectSettingsPage accountId="acc" />)

    await user.click(await screen.findByRole("combobox", { name: "SystemOne model" }))
    await user.click(screen.getByRole("option", { name: /Custom model ID/ }))

    const input = screen.getByRole("textbox", { name: "Custom SystemOne model" })
    expect(input).toHaveValue("typesafe/jev-1.14")

    await user.clear(input)
    expect(input).toHaveAttribute("aria-invalid", "true")
    expect(screen.getByText("Enter a value")).toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Save changes" }))
    expect(screen.getByText("Fix the highlighted fields before saving")).toBeInTheDocument()
    expect(stub.requests.filter((req) => req.method === "PUT")).toHaveLength(0)

    await user.type(input, "  openai/gpt-4o-mini  ")
    expect(input).not.toHaveAttribute("aria-invalid")
    await user.click(screen.getByRole("button", { name: "Save changes" }))
    await screen.findByText("Settings saved")

    expect(stub.requests.find((req) => req.method === "PUT")?.body).toEqual({
      expected_revision: 4,
      execution: { serper_intent_model: "openai/gpt-4o-mini" },
    })
  })

  it("validates confidence and timeout bounds before saving", async () => {
    const stub = installSettingsStub()
    const user = userEvent.setup()
    renderInProject(<ProjectSettingsPage accountId="acc" />)

    const confidence = await screen.findByRole("spinbutton", { name: "Minimum confidence" })
    await user.clear(confidence)
    await user.type(confidence, "1.5")
    expect(confidence).toHaveAttribute("aria-invalid", "true")
    expect(screen.getByText("Enter a number from 0 to 1")).toBeInTheDocument()

    const timeout = screen.getByRole("spinbutton", { name: "Classifier timeout" })
    await user.clear(timeout)
    await user.type(timeout, "50")
    expect(timeout).toHaveAttribute("aria-invalid", "true")
    expect(screen.getByText("Enter a whole number from 100 to 5,000")).toBeInTheDocument()

    expect(screen.getByText("2 fields to fix")).toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Save changes" }))
    expect(stub.requests.filter((req) => req.method === "PUT")).toHaveLength(0)
  })

  it("shows custom stored model with override hint and sends null when Reset is clicked", async () => {
    const stub = installWorkspaceStub((req) => {
      if (req.method === "GET" && req.url === SETTINGS_URL) {
        return ok(
          settingsResolutionFixture({
            projectId: PROJECT_ALPHA_ID,
            seeds: {
              "execution.serper_intent_model": {
                value: "anthropic/claude-haiku-4.5",
                systemDefault: "typesafe/jev-1.14",
                override: "anthropic/claude-haiku-4.5",
              },
            },
          })
        )
      }
      if (req.method === "PUT" && req.url === SETTINGS_URL) {
        return ok(settingsResolutionFixture({ projectId: PROJECT_ALPHA_ID, projectRevision: 5 }))
      }
      return err(404, null)
    })
    const user = userEvent.setup()
    renderInProject(<ProjectSettingsPage accountId="acc" />)

    const row = await screen.findByTestId("settings-field-execution.serper_intent_model")
    expect(within(row).getByRole("combobox", { name: "SystemOne model" })).toHaveTextContent("Custom model ID")
    expect(within(row).getByRole("textbox", { name: "Custom SystemOne model" })).toHaveValue(
      "anthropic/claude-haiku-4.5"
    )
    expect(within(row).getByText("Overrides system default (typesafe/jev-1.14)")).toBeInTheDocument()

    await user.click(within(row).getByRole("button", { name: "Reset SystemOne model" }))
    expect(within(row).getByText("Will reset to system default on save")).toBeInTheDocument()
    expect(within(row).getByRole("combobox", { name: "SystemOne model" })).toHaveTextContent(
      "TypeSafe Jev 1.14 (default)"
    )

    await user.click(screen.getByRole("button", { name: "Save changes" }))
    await screen.findByText("Settings saved")
    expect(stub.requests.find((req) => req.method === "PUT")?.body).toEqual({
      expected_revision: 4,
      execution: { serper_intent_model: null },
    })
  })

  it("keeps custom model input mounted and focused when typing after Reset", async () => {
    installWorkspaceStub((req) => {
      if (req.method === "GET" && req.url === SETTINGS_URL) {
        return ok(
          settingsResolutionFixture({
            projectId: PROJECT_ALPHA_ID,
            seeds: {
              "execution.serper_intent_model": {
                value: "anthropic/claude-haiku-4.5",
                systemDefault: "typesafe/jev-1.14",
                override: "anthropic/claude-haiku-4.5",
              },
            },
          })
        )
      }
      return err(404, null)
    })
    const user = userEvent.setup()
    renderInProject(<ProjectSettingsPage accountId="acc" />)

    const row = await screen.findByTestId("settings-field-execution.serper_intent_model")
    await user.click(within(row).getByRole("button", { name: "Reset SystemOne model" }))
    await user.click(within(row).getByRole("combobox", { name: "SystemOne model" }))
    await user.click(screen.getByRole("option", { name: /Custom model ID/ }))

    const input = within(row).getByRole("textbox", { name: "Custom SystemOne model" })
    await user.clear(input)
    await user.type(input, "openai/gpt-4o-mini")
    expect(within(row).getByRole("textbox", { name: "Custom SystemOne model" })).toBe(input)
    expect(input).toHaveFocus()
    expect(input).toHaveValue("openai/gpt-4o-mini")
  })
})
