import { afterEach, describe, expect, it, vi } from "vitest"
import { render, screen, waitFor, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { MemoryRouter, useLocation } from "react-router"
import App from "@/App"
import type { StorageConfigResponse } from "@/domains/storage"
import { SystemStoragePage } from "@/features/system-storage"
import { answerWorkspaceAccess, projectFixture } from "@/test/accessFixtures"
import { agentAccountFixture } from "@/test/authFixtures"
import { installFakeChannel, installImmediateLocks, removeLocks } from "@/test/browserStubs"
import { err, installAuthStub, installFetchStub, ok, type RecordedRequest } from "@/test/fetchMock"

type View = StorageConfigResponse

function fixture(over: { revision?: number; cache_revision?: number; allow_private_endpoints?: boolean; sql?: Partial<View["sql"]> } = {}): View {
  return {
    revision: over.revision ?? 1,
    cache_revision: over.cache_revision ?? 0,
    allow_private_endpoints: over.allow_private_endpoints ?? false,
    sql: {
      engine: "sqlite", deployment_mode: "local", host: null, port: null, database: "polyweb.db", username: null, ssl_mode: "disable", pool_size: 10,
      connect_timeout_seconds: 10, password_configured: false, active_engine: "sqlite", configured_engine: "sqlite", restart_required: false,
      redacted_dsn: "sqlite:///polyweb.db", ...over.sql,
    },
  }
}

const CONFIG = "/api/v1/system/storage/config"
type Handler = (req: RecordedRequest) => Response | undefined

function setup(initial: View, handler: Handler = () => undefined) {
  const user = userEvent.setup()
  const stub = installFetchStub((req) => handler(req) ?? (req.url === CONFIG && req.method === "GET" ? ok(initial) : err(404, { detail: "unexpected" })))
  render(<MemoryRouter><SystemStoragePage /></MemoryRouter>)
  return { user, stub, puts: () => stub.requestsTo(CONFIG).filter((r) => r.method === "PUT") }
}
const saveBar = () => screen.getByRole("region", { name: "Unsaved changes" })

function LocationProbe() {
  return <div data-testid="location">{useLocation().pathname}</div>
}

afterEach(() => {
  removeLocks()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe("SystemStoragePage", () => {
  it("loads SQL storage settings and saves pool and database edits", async () => {
    const saved = fixture({ revision: 2, sql: { database: "custom.db", pool_size: 20 } })
    const { user, puts } = setup(fixture(), (req) => (req.method === "PUT" ? ok(saved) : undefined))
    await screen.findByRole("heading", { name: "Storage" })
    expect(screen.getAllByRole("tab").map((tab) => tab.textContent)).toEqual(["SQL database"])
    expect(screen.getByRole("radio", { name: /^Embedded SQLite/ })).toBeChecked()
    expect(screen.getByRole("radio", { name: /^PostgreSQL/ })).toBeDisabled()
    expect(screen.queryByRole("radio", { name: /^MySQL/ })).toBeNull()
    expect(screen.getByLabelText("Database file")).toHaveValue("polyweb.db")

    const db = screen.getByLabelText("Database file")
    await user.clear(db)
    await user.type(db, "custom.db")
    const pool = screen.getByLabelText("Pool size")
    await user.clear(pool)
    await user.type(pool, "20")
    expect(saveBar()).toHaveTextContent("2 unsaved changes")

    await user.click(within(saveBar()).getByRole("button", { name: "Save changes" }))
    await screen.findByText("Storage settings saved")
    expect(puts()).toHaveLength(1)
    expect(puts()[0]?.body).toEqual({
      expected_revision: 1,
      sql: { engine: "sqlite", deployment_mode: "local", database: "custom.db", pool_size: 20, connect_timeout_seconds: 10 },
    })
    expect(screen.queryByRole("region", { name: "Unsaved changes" })).toBeNull()
  })

  it("blocks saving invalid fields and supports discarding drafts", async () => {
    const { user, puts } = setup(fixture())
    await screen.findByRole("heading", { name: "Storage" })
    const pool = screen.getByLabelText("Pool size")
    await user.clear(pool)
    await user.type(pool, "500")
    expect(saveBar()).toHaveTextContent("1 field to fix")

    await user.click(within(saveBar()).getByRole("button", { name: "Save changes" }))
    expect(await screen.findByText("Fix the highlighted fields before saving")).toBeInTheDocument()
    expect(puts()).toHaveLength(0)

    await user.click(within(saveBar()).getByRole("button", { name: "Discard" }))
    expect(screen.getByLabelText("Pool size")).toHaveValue(10)
    expect(screen.queryByRole("region", { name: "Unsaved changes" })).toBeNull()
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
