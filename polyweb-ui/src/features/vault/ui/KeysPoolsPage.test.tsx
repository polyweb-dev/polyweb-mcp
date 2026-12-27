import { beforeEach, describe, expect, it, vi } from "vitest"
import { render, screen, waitFor, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import type { ReactElement } from "react"
import { ApiError } from "@/shared/api/http"
import { NotificationsContext } from "@/shared/notifications/context"
import { KeysPoolsPage } from "./KeysPoolsPage"
import { MemoryRouter, Route, Routes } from "react-router"

/** The page reads `?add=1`, so it renders inside a router. */
function renderPage(ui: ReactElement, path = "/account/keys") {
  return render(<MemoryRouter initialEntries={[path]}>{ui}</MemoryRouter>)
}

const api = vi.hoisted(() => ({
  listVaultKeys: vi.fn(), listVaultProjects: vi.fn(), listKeyPools: vi.fn(),
  createVaultKey: vi.fn(), updateVaultKey: vi.fn(), rotateVaultKey: vi.fn(),
  deleteVaultKey: vi.fn(), createKeyPool: vi.fn(), updateKeyPool: vi.fn(),
  deleteKeyPool: vi.fn(), copyKeyPool: vi.fn(), assignKeyPool: vi.fn(), unassignKeyPool: vi.fn(),
  getVaultOAuth: vi.fn(), startVaultOAuth: vi.fn(), pollVaultOAuth: vi.fn(), disconnectVaultOAuth: vi.fn(),
}))
vi.mock("@/domains/auth", () => ({ useAuth: () => ({ account: { id: "account-1" } }) }))
vi.mock("@/domains/vault", async (importOriginal) => ({ ...await importOriginal<typeof import("@/domains/vault")>(), ...api }))

const key = {
  id: "k1", provider_type: "tavily", label: "Main", auth_mode: "api_key", status: "active",
  generation: 3, created_at: "", capacity: null, overcommit: true, contention_mode: "equal" as const, pool_count: 1,
}
const pool = {
  id: "pool1", credential_id: "k1", provider_type: "tavily", label: "Research", project_id: "p1", rate: { limit: 60, window_seconds: 60 },
  budget: null, budget_used_usd: 0, operations: ["search", "fetch"], operation_limits: null,
}

beforeEach(() => {
  vi.resetAllMocks()
  api.listVaultKeys.mockResolvedValue([])
  api.listVaultProjects.mockResolvedValue([{ id: "p1", name: "Research", available_providers: ["tavily"] }])
  api.listKeyPools.mockResolvedValue([])
})

describe("KeysPoolsPage", () => {
  it("keeps ambiguous and successful bulk providers visible, then reloads and summarises on Done", async () => {
    api.listVaultKeys.mockResolvedValue([
      { ...key, id: "b1", provider_type: "brave", label: "First" },
      { ...key, id: "b2", provider_type: "brave", label: "Second" },
      { ...key, id: "k-keenable", provider_type: "keenable", label: "Keenable key", auth_mode: "keyless" },
    ])
    api.listVaultProjects.mockResolvedValue([{ id: "p1", name: "Alpha", available_providers: ["brave", "keenable"] }])
    api.listKeyPools.mockResolvedValue([])
    api.createKeyPool.mockImplementation(async (keyId: string, input: { label: string; project_id: string }) =>
      ({ ...pool, id: `pool-${keyId}`, credential_id: keyId, provider_type: "keenable", label: input.label, project_id: input.project_id }))
    const showToast = vi.fn()
    renderPage(<NotificationsContext.Provider value={{ toasts: [], showToast, dismissToast: vi.fn() }}><KeysPoolsPage /></NotificationsContext.Provider>)
    const user = userEvent.setup()
    await user.click(await screen.findByRole("button", { name: "More actions" }))
    await user.click(await screen.findByRole("button", { name: "Share keys with a project" }))
    const dialog = screen.getByRole("dialog", { name: "Share keys with a project" })
    await user.click(within(dialog).getByRole("combobox", { name: "Project" }))
    await user.click(await screen.findByRole("option", { name: "Alpha" }))
    await user.click(within(dialog).getByRole("button", { name: "Share 2 keys" }))
    // Both outcomes stay visible with named explanations; nothing auto-closes or reloads.
    expect(await within(dialog).findByText(/Brave Search: 2 keys \(First, Second\)/)).toBeInTheDocument()
    expect(await within(dialog).findByText(/Keenable: set up as/)).toBeInTheDocument()
    expect(screen.getByRole("dialog", { name: "Share keys with a project" })).toBeInTheDocument()
    expect(showToast).not.toHaveBeenCalled()
    expect(api.listVaultKeys).toHaveBeenCalledTimes(1)
    expect(api.createKeyPool).toHaveBeenCalledTimes(1)
    // Done closes with a created/blocked summary and reloads the table.
    await user.click(within(dialog).getByRole("button", { name: "Done" }))
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Share keys with a project" })).toBeNull())
    expect(showToast).toHaveBeenCalledWith("Set up 1 provider, 1 blocked", "warning")
    await waitFor(() => expect(api.listVaultKeys).toHaveBeenCalledTimes(2))
  })

  it("keeps a blocked keyless default visible after partial success until Done", async () => {
    api.listVaultKeys.mockResolvedValue([
      { ...key, id: "k1", provider_type: "keenable", label: "A", auth_mode: "keyless" },
      { ...key, id: "k2", provider_type: "keenable", label: "B", auth_mode: "keyless" },
    ])
    api.listVaultProjects.mockResolvedValue([{ id: "p1", name: "Alpha", available_providers: ["keenable", "tavily"] }])
    api.listKeyPools.mockResolvedValue([])
    api.createVaultKey.mockImplementation(async (input: { provider_type: string }) => ({ ...key, id: `new-${input.provider_type}`, provider_type: input.provider_type, auth_mode: "keyless" }))
    api.createKeyPool.mockImplementation(async (keyId: string, input: { label: string; project_id: string }) =>
      ({ ...pool, id: `pool-${keyId}`, credential_id: keyId, label: input.label, project_id: input.project_id }))
    const showToast = vi.fn()
    renderPage(<NotificationsContext.Provider value={{ toasts: [], showToast, dismissToast: vi.fn() }}><KeysPoolsPage /></NotificationsContext.Provider>)
    const user = userEvent.setup()
    await user.click(await screen.findByRole("button", { name: "More actions" }))
    await user.click(await screen.findByRole("button", { name: "Free providers for a project" }))
    const dialog = screen.getByRole("dialog", { name: "Free providers for a project" })
    await user.click(within(dialog).getByRole("combobox", { name: "Project" }))
    await user.click(await screen.findByRole("option", { name: "Alpha" }))
    await user.click(within(dialog).getByRole("button", { name: "Turn on free providers" }))
    expect(await within(dialog).findByText(/Keenable: 2 keyless keys \(A, B\)/)).toBeInTheDocument()
    expect(await within(dialog).findByText(/Tavily: set up as/)).toBeInTheDocument()
    expect(showToast).not.toHaveBeenCalled()
    await user.click(within(dialog).getByRole("button", { name: "Done" }))
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Free providers for a project" })).toBeNull())
    expect(showToast).toHaveBeenCalledWith("Free providers for Alpha: Set up 1 provider, 1 blocked", "warning")
    await waitFor(() => expect(api.listVaultKeys).toHaveBeenCalledTimes(2))
  })

  it("opens free providers for a new project from ?free= and returns to the project", async () => {
    api.listVaultKeys.mockResolvedValue([])
    api.listVaultProjects.mockResolvedValue([{ id: "p1", name: "Alpha", available_providers: ["keenable", "tavily"] }])
    api.listKeyPools.mockResolvedValue([])
    api.createVaultKey.mockImplementation(async (input: { provider_type: string }) => ({ ...key, id: `new-${input.provider_type}`, provider_type: input.provider_type, auth_mode: "keyless" }))
    api.createKeyPool.mockImplementation(async (keyId: string, input: { label: string; project_id: string }) =>
      ({ ...pool, id: `pool-${keyId}`, credential_id: keyId, label: input.label, project_id: input.project_id }))
    const showToast = vi.fn()
    render(<MemoryRouter initialEntries={["/account/keys?free=p1"]}>
      <NotificationsContext.Provider value={{ toasts: [], showToast, dismissToast: vi.fn() }}>
        <Routes>
          <Route path="/account/keys" element={<KeysPoolsPage />} />
          <Route path="/p/:projectId" element={<p>Project page</p>} />
        </Routes>
      </NotificationsContext.Provider>
    </MemoryRouter>)
    const dialog = await screen.findByRole("dialog", { name: "Free providers for a project" })
    await waitFor(() => expect(within(dialog).getByRole("combobox", { name: "Project" })).toHaveTextContent("Alpha"))
    await userEvent.setup().click(within(dialog).getByRole("button", { name: "Turn on free providers" }))
    expect(await screen.findByText("Project page")).toBeInTheDocument()
    expect(showToast).toHaveBeenCalledWith("Free providers ready for Alpha", "success")
  })

  it("stays on /account/keys when dismissing a partially blocked ?free= run so the user can fix the blocked key row", async () => {
    api.listVaultKeys.mockResolvedValue([
      { ...key, id: "ka", provider_type: "keenable", label: "A", auth_mode: "keyless" },
      { ...key, id: "kb", provider_type: "keenable", label: "B", auth_mode: "keyless" },
    ])
    api.listVaultProjects.mockResolvedValue([{ id: "p1", name: "Alpha", available_providers: ["keenable", "tavily"] }])
    api.listKeyPools.mockResolvedValue([])
    api.createVaultKey.mockImplementation(async (input: { provider_type: string }) => ({ ...key, id: `new-${input.provider_type}`, provider_type: input.provider_type, auth_mode: "keyless" }))
    api.createKeyPool.mockImplementation(async (keyId: string, input: { label: string; project_id: string }) =>
      ({ ...pool, id: `pool-${keyId}`, credential_id: keyId, label: input.label, project_id: input.project_id }))
    const showToast = vi.fn()
    render(<MemoryRouter initialEntries={["/account/keys?free=p1"]}>
      <NotificationsContext.Provider value={{ toasts: [], showToast, dismissToast: vi.fn() }}>
        <Routes>
          <Route path="/account/keys" element={<KeysPoolsPage />} />
          <Route path="/p/:projectId" element={<p>Project page</p>} />
        </Routes>
      </NotificationsContext.Provider>
    </MemoryRouter>)
    const user = userEvent.setup()
    const dialog = await screen.findByRole("dialog", { name: "Free providers for a project" })
    await waitFor(() => expect(within(dialog).getByRole("combobox", { name: "Project" })).toHaveTextContent("Alpha"))
    await user.click(within(dialog).getByRole("button", { name: "Turn on free providers" }))
    expect(await within(dialog).findByText(/Keenable: 2 keyless keys \(A, B\)/)).toBeInTheDocument()
    await user.click(within(dialog).getByRole("button", { name: "Done" }))
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Free providers for a project" })).toBeNull())
    // User was instructed to resolve Keenable from the key row; dismissing Done must not eject them to /p/p1.
    expect(screen.queryByText("Project page")).toBeNull()
  })

  it("does not follow an unvalidated path-traversal ?free= value outside /p/ after creating defaults", async () => {
    api.listVaultKeys.mockResolvedValue([])
    api.listVaultProjects.mockResolvedValue([{ id: "p1", name: "Alpha", available_providers: ["keenable", "tavily"] }])
    api.listKeyPools.mockResolvedValue([])
    api.createVaultKey.mockImplementation(async (input: { provider_type: string }) => ({ ...key, id: `new-${input.provider_type}`, provider_type: input.provider_type, auth_mode: "keyless" }))
    api.createKeyPool.mockImplementation(async (keyId: string, input: { label: string; project_id: string }) =>
      ({ ...pool, id: `pool-${keyId}`, credential_id: keyId, label: input.label, project_id: input.project_id }))
    const showToast = vi.fn()
    render(<MemoryRouter initialEntries={["/account/keys?free=../system/updates"]}>
      <NotificationsContext.Provider value={{ toasts: [], showToast, dismissToast: vi.fn() }}>
        <Routes>
          <Route path="/account/keys" element={<KeysPoolsPage />} />
          <Route path="/p/:projectId" element={<p>Project page</p>} />
          <Route path="/system/updates" element={<p>Updates page (traversed!)</p>} />
        </Routes>
      </NotificationsContext.Provider>
    </MemoryRouter>)
    const user = userEvent.setup()
    const dialog = await screen.findByRole("dialog", { name: "Free providers for a project" })
    await user.click(within(dialog).getByRole("combobox", { name: "Project" }))
    await user.click(await screen.findByRole("option", { name: "Alpha" }))
    await user.click(within(dialog).getByRole("button", { name: "Turn on free providers" }))
    await waitFor(() => expect(showToast).toHaveBeenCalled())
    expect(screen.queryByText("Updates page (traversed!)")).toBeNull()
  })

  it("opens the add-key dialog once from ?add=1", async () => {
    api.listVaultKeys.mockResolvedValue([])
    api.listVaultProjects.mockResolvedValue([])
    api.listKeyPools.mockResolvedValue([])
    renderPage(<KeysPoolsPage />, "/account/keys?add=1")
    expect(await screen.findByRole("dialog", { name: "Add key" })).toBeInTheDocument()
  })

  it("shows a calm state when the vault endpoint is not available", async () => {
    api.listVaultKeys.mockRejectedValue(new ApiError(404, "Not found", null))
    renderPage(<KeysPoolsPage />)
    expect(await screen.findByText("Provider keys are not available yet")).toBeInTheDocument()
  })

  it("lists every provider without a key, each opening the add dialog with that provider chosen", async () => {
    const user = userEvent.setup()
    api.listVaultKeys.mockResolvedValue([key])
    renderPage(<KeysPoolsPage />)
    const missing = await screen.findByRole("table", { name: "Providers without a key" })
    expect(screen.getByRole("heading", { name: "Add a provider key" })).toBeInTheDocument()
    expect(within(missing).queryByText("Tavily")).toBeNull()
    expect(within(missing).getByText("Free tier available")).toBeInTheDocument()
    await user.click(within(missing).getByRole("button", { name: "Add Exa key" }))
    const dialog = await screen.findByRole("dialog")
    expect(within(dialog).getByRole("combobox", { name: "Provider" })).toHaveTextContent("Exa")
    expect(within(dialog).getByLabelText("Label")).toHaveValue("Exa key")
  })

  it("invites the first key with the provider list when no key exists", async () => {
    renderPage(<KeysPoolsPage />)
    expect(await screen.findByRole("heading", { name: "Add your first provider key" })).toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Add Tavily key" })).toBeInTheDocument()
  })

  it("saves a key with overcommit on and clears a secret after failure", async () => {
    api.createVaultKey.mockRejectedValue(new ApiError(409, "conflict", null))
    renderPage(<KeysPoolsPage />)
    const user = userEvent.setup()
    await user.click((await screen.findAllByRole("button", { name: "Add key" }))[0]!)
    const dialog = screen.getByRole("dialog", { name: "Add key" })
    await user.clear(within(dialog).getByLabelText("Label"))
    await user.type(within(dialog).getByLabelText("Label"), "Main")
    await user.type(within(dialog).getByLabelText("API key"), "secret")
    await user.click(within(dialog).getByRole("button", { name: "Add key" }))
    await screen.findByText("The key did not save. A key with this label exists")
    expect(within(dialog).getByLabelText("API key")).toHaveValue("")
    expect(api.createVaultKey).toHaveBeenCalledWith(expect.objectContaining({ overcommit: true, contention_mode: "equal", secret: "secret" }))
  })

  it("shows provider logos and submits the wire ID for You.com", async () => {
    api.createVaultKey.mockResolvedValue(key)
    renderPage(<KeysPoolsPage />)
    const user = userEvent.setup()
    await user.click((await screen.findAllByRole("button", { name: "Add key" }))[0]!)
    const dialog = screen.getByRole("dialog", { name: "Add key" })
    await user.click(within(dialog).getByRole("combobox", { name: "Provider" }))
    const option = await screen.findByRole("option", { name: "You.com" })
    expect(within(option).getAllByTestId("provider-logo-youcom")[0]).toBeInTheDocument()
    await user.click(option)
    expect(within(dialog).getAllByTestId("provider-logo-youcom")[0]).toBeInTheDocument()
    expect(within(dialog).getByLabelText("Label")).toHaveValue("You.com key")
    await user.clear(within(dialog).getByLabelText("Label"))
    await user.type(within(dialog).getByLabelText("Label"), "You key")
    await user.type(within(dialog).getByLabelText("API key"), "secret")
    await user.click(within(dialog).getByRole("button", { name: "Add key" }))
    await waitFor(() => expect(api.createVaultKey).toHaveBeenCalledWith(expect.objectContaining({ provider_type: "you" })))
  })

  it("shows key policy controls only under Advanced and saves their values", async () => {
    api.createVaultKey.mockResolvedValue(key)
    renderPage(<KeysPoolsPage />)
    const user = userEvent.setup()
    await user.click((await screen.findAllByRole("button", { name: "Add key" }))[0]!)
    const dialog = screen.getByRole("dialog", { name: "Add key" })
    expect(within(dialog).queryByRole("switch", { name: "Share spare capacity" })).not.toBeInTheDocument()
    await user.click(within(dialog).getByRole("button", { name: "Advanced" }))
    await user.click(within(dialog).getByRole("switch", { name: "Share spare capacity" }))
    await user.click(within(dialog).getByRole("combobox", { name: "When projects compete" }))
    await user.click(await screen.findByRole("option", { name: "By project limit" }))
    await user.clear(within(dialog).getByLabelText("Label"))
    await user.type(within(dialog).getByLabelText("Label"), "Main")
    await user.type(within(dialog).getByLabelText("API key"), "secret")
    await user.click(within(dialog).getByRole("button", { name: "Add key" }))
    await waitFor(() => expect(api.createVaultKey).toHaveBeenCalledWith(expect.objectContaining({ overcommit: false, contention_mode: "ratio" })))
  })

  it("creates a pool with supported operations and the default rate", async () => {
    api.listVaultKeys.mockResolvedValue([key])
    api.createKeyPool.mockResolvedValue(pool)
    renderPage(<KeysPoolsPage />)
    const user = userEvent.setup()
    await user.click(await screen.findByRole("button", { name: "Actions for Main" }))
    await user.click(await screen.findByRole("button", { name: "Share with a project" }))
    const dialog = screen.getByRole("dialog", { name: "Share Tavily key with a project" })
    expect(within(dialog).getByRole("checkbox", { name: "Search" })).toBeChecked()
    expect(within(dialog).getByRole("checkbox", { name: "Fetch" })).toBeChecked()
    await user.click(within(dialog).getByRole("button", { name: "Share key" }))
    await waitFor(() => expect(api.createKeyPool).toHaveBeenCalledWith("k1", expect.objectContaining({
      project_id: "p1", operations: ["search", "fetch"], rate: { limit: 60, window_seconds: 60 }, budget: null,
    })))
  })

  it("confirms before removing an operation from an assigned pool", async () => {
    api.listVaultKeys.mockResolvedValue([key])
    api.listKeyPools.mockResolvedValue([pool])
    api.updateKeyPool.mockResolvedValue(pool)
    renderPage(<KeysPoolsPage />)
    const user = userEvent.setup()
    await user.click(await screen.findByRole("button", { name: "Projects using Main" }))
    await user.click(screen.getByRole("button", { name: "Actions for Research" }))
    await user.click(await screen.findByRole("button", { name: "Edit limits" }))
    await user.click(screen.getByRole("checkbox", { name: "Fetch" }))
    await user.click(screen.getByRole("button", { name: "Save changes" }))
    expect(api.updateKeyPool).not.toHaveBeenCalled()
    const confirm = screen.getByRole("dialog", { name: "Stop Tavily Fetch" })
    expect(within(confirm).getByText("Tavily leaves this project's Fetch order. Search stays on")).toBeInTheDocument()
    await user.click(within(confirm).getByRole("button", { name: "Stop Fetch" }))
    await waitFor(() => expect(api.updateKeyPool).toHaveBeenCalledWith("pool1", expect.objectContaining({ operations: ["search"] })))
  })

  it("blocks a pool without an allowed operation", async () => {
    api.listVaultKeys.mockResolvedValue([key])
    renderPage(<KeysPoolsPage />)
    const user = userEvent.setup()
    await user.click(await screen.findByRole("button", { name: "Actions for Main" }))
    await user.click(await screen.findByRole("button", { name: "Share with a project" }))
    await user.click(screen.getByRole("checkbox", { name: "Search" }))
    await user.click(screen.getByRole("checkbox", { name: "Fetch" }))
    expect(screen.getByText("Select at least one operation")).toBeInTheDocument()
    expect(within(screen.getByRole("dialog", { name: "Share Tavily key with a project" })).getByRole("button", { name: "Share key" })).toBeDisabled()
    expect(api.createKeyPool).not.toHaveBeenCalled()
  })

  it("submits a monthly USD budget with cents", async () => {
    api.listVaultKeys.mockResolvedValue([key])
    api.createKeyPool.mockResolvedValue(pool)
    renderPage(<KeysPoolsPage />)
    const user = userEvent.setup()
    await user.click(await screen.findByRole("button", { name: "Actions for Main" }))
    await user.click(await screen.findByRole("button", { name: "Share with a project" }))
    expect(screen.queryByText(/Calls with no known cost/)).not.toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Customize limits" }))
    await user.click(screen.getByRole("switch", { name: "Budget" }))
    await user.type(screen.getByLabelText("Budget (USD)"), "12.50")
    await user.click(within(screen.getByRole("dialog", { name: "Share Tavily key with a project" })).getByRole("button", { name: "Share key" }))
    await waitFor(() => expect(api.createKeyPool).toHaveBeenCalledWith("k1", expect.objectContaining({ budget: { limit: 12.5, period: "month" } })))
  })

  it("saves rate unit and separate operation limits from shared controls", async () => {
    api.listVaultKeys.mockResolvedValue([key])
    api.createKeyPool.mockResolvedValue(pool)
    renderPage(<KeysPoolsPage />)
    const user = userEvent.setup()
    await user.click(await screen.findByRole("button", { name: "Actions for Main" }))
    await user.click(await screen.findByRole("button", { name: "Share with a project" }))
    const dialog = screen.getByRole("dialog", { name: "Share Tavily key with a project" })
    expect(within(dialog).getByTestId("provider-logo-tavily")).toBeInTheDocument()
    expect(within(dialog).queryByRole("button", { name: "Advanced" })).not.toBeInTheDocument()
    await user.click(within(dialog).getByRole("combobox", { name: "Rate unit" }))
    await user.click(await screen.findByRole("option", { name: "Per hour" }))
    await user.click(within(dialog).getByRole("button", { name: "Customize limits" }))
    await user.click(within(dialog).getByRole("switch", { name: "Limit Search and Fetch separately" }))
    await user.clear(within(dialog).getByLabelText("Search requests"))
    await user.type(within(dialog).getByLabelText("Search requests"), "12")
    await user.click(within(dialog).getByRole("button", { name: "Share key" }))
    await waitFor(() => expect(api.createKeyPool).toHaveBeenCalledWith("k1", expect.objectContaining({
      rate: { limit: 60, window_seconds: 3600 }, operation_limits: { search: 12, fetch: 60 },
    })))
  })

  it("sends the expected generation and clears a stale rotation secret", async () => {
    api.listVaultKeys.mockResolvedValue([key])
    api.rotateVaultKey.mockRejectedValue(new ApiError(409, "conflict", null))
    renderPage(<KeysPoolsPage />)
    const user = userEvent.setup()
    await user.click(await screen.findByRole("button", { name: "Actions for Main" }))
    await user.click(await screen.findByRole("button", { name: "Rotate key" }))
    const dialog = screen.getByRole("dialog", { name: "Rotate key" })
    await user.type(within(dialog).getByLabelText("API key"), "new-secret")
    await user.click(within(dialog).getByRole("button", { name: "Rotate key" }))
    expect(await within(dialog).findByText("The key changed in another window. Reload and try again")).toBeInTheDocument()
    expect(api.rotateVaultKey).toHaveBeenCalledWith("k1", 3, "new-secret")
    expect(within(dialog).getByLabelText("API key")).toHaveValue("")
  })

  it("shows pool and project impact before deleting a key", async () => {
    api.listVaultKeys.mockResolvedValue([key])
    api.listKeyPools.mockResolvedValue([pool])
    renderPage(<KeysPoolsPage />)
    const user = userEvent.setup()
    await user.click(await screen.findByRole("button", { name: "Actions for Main" }))
    await user.click(await screen.findByRole("button", { name: "Delete key" }))
    expect(screen.getByText("Delete this key. Research loses access to Tavily")).toBeInTheDocument()
    expect(api.deleteVaultKey).not.toHaveBeenCalled()
  })

  it("sorts keys and names each affected project once", async () => {
    api.listVaultKeys.mockResolvedValue([key, { ...key, id: "k2", label: "Brave key", provider_type: "brave" }])
    api.listKeyPools.mockImplementation((id: string) => Promise.resolve(id === "k1" ? [
      pool, { ...pool, id: "pool2", project_id: "p2" }, { ...pool, id: "pool3", project_id: null },
    ] : []))
    api.listVaultProjects.mockResolvedValue([
      { id: "p1", name: "Research", available_providers: ["tavily"] },
      { id: "p2", name: "Docs", available_providers: ["tavily"] },
    ])
    renderPage(<KeysPoolsPage />)
    const user = userEvent.setup()
    const rows = await screen.findAllByRole("row")
    expect(within(rows[1]!).getByText("Brave key")).toBeInTheDocument()
    expect(screen.getByRole("columnheader", { name: "Used by" })).toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Docs, Research" })).toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Not used yet" })).toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Actions for Main" }))
    await user.click(await screen.findByRole("button", { name: "Delete key" }))
    expect(screen.getByText("Delete this key. Docs, Research lose access to Tavily")).toBeInTheDocument()
  })

  it("copies a pool to the selected project", async () => {
    api.listVaultKeys.mockResolvedValue([key])
    api.listKeyPools.mockResolvedValue([pool])
    api.listVaultProjects.mockResolvedValue([
      { id: "p1", name: "Research", available_providers: ["tavily"] },
      { id: "p2", name: "Docs", available_providers: ["tavily"] },
    ])
    api.copyKeyPool.mockResolvedValue(pool)
    renderPage(<KeysPoolsPage />)
    const user = userEvent.setup()
    await user.click(await screen.findByRole("button", { name: "Projects using Main" }))
    await user.click(screen.getByRole("button", { name: "Actions for Research" }))
    await user.click(await screen.findByRole("button", { name: "Copy to another project" }))
    const dialog = screen.getByRole("dialog", { name: "Copy to another project" })
    await user.click(within(dialog).getByRole("combobox", { name: "Copy to project" }))
    await user.click(await screen.findByRole("option", { name: "Docs" }))
    await user.click(within(dialog).getByRole("button", { name: "Copy" }))
    await waitFor(() => expect(api.copyKeyPool).toHaveBeenCalledWith("pool1", "p2", "Docs"))
  })

  it("opens Copy to another project as a centred dialog, like every other dialog", async () => {
    api.listVaultKeys.mockResolvedValue([key])
    api.listKeyPools.mockResolvedValue([pool])
    api.listVaultProjects.mockResolvedValue([
      { id: "p1", name: "Research", available_providers: ["tavily"] },
      { id: "p2", name: "Docs", available_providers: ["tavily"] },
    ])
    renderPage(<KeysPoolsPage />)
    const user = userEvent.setup()
    await user.click(await screen.findByRole("button", { name: "Projects using Main" }))
    await user.click(screen.getByRole("button", { name: "Actions for Research" }))
    await user.click(await screen.findByRole("button", { name: "Copy to another project" }))
    const dialog = screen.getByRole("dialog", { name: "Copy to another project" })
    expect(dialog.closest("[data-placement]")).toHaveAttribute("data-placement", "center")
  })

  it("reports deleted pools and projects from the deletion response", async () => {
    const showToast = vi.fn()
    api.listVaultKeys.mockResolvedValue([key])
    api.listKeyPools.mockResolvedValue([pool])
    api.deleteVaultKey.mockResolvedValue({ deleted_pools: [
      { id: "pool1", project_id: "p1" }, { id: "new-pool", project_id: "new-project" },
    ] })
    renderPage(<NotificationsContext.Provider value={{ toasts: [], showToast, dismissToast: vi.fn() }}><KeysPoolsPage /></NotificationsContext.Provider>)
    const user = userEvent.setup()
    await user.click(await screen.findByRole("button", { name: "Actions for Main" }))
    await user.click(await screen.findByRole("button", { name: "Delete key" }))
    await user.click(within(screen.getByRole("dialog", { name: "Delete key Main" })).getByRole("button", { name: "Delete key" }))
    await waitFor(() => expect(showToast).toHaveBeenCalledWith("Key deleted. Research, Unavailable project no longer use it", "success"))
  })

  it("shows current pool budget usage in the list and edit dialog", async () => {
    api.listVaultKeys.mockResolvedValue([key])
    api.listKeyPools.mockResolvedValue([{ ...pool, budget: { limit: 10, period: "week" }, budget_used_usd: 2.5 }])
    renderPage(<KeysPoolsPage />)
    const user = userEvent.setup()
    await user.click(await screen.findByRole("button", { name: "Projects using Main" }))
    expect(screen.getByText("$2.50 of $10.00 this week")).toBeInTheDocument()
    expect(screen.getByRole("progressbar", { name: "Budget used for Research" })).toHaveAttribute("aria-valuenow", "25")
    expect(screen.queryByText("Calls with no known cost do not count. Resets each period")).not.toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Actions for Research" }))
    await user.click(await screen.findByRole("button", { name: "Edit limits" }))
    const dialog = screen.getByRole("dialog", { name: "Edit Tavily limits" })
    expect(within(dialog).getByText("$2.50 of $10.00 this week")).toBeInTheDocument()
    expect(within(dialog).getByText("Calls with no known cost do not count. Resets each period")).toBeInTheDocument()
  })

  it("keeps Customize limits open when turning off an existing Budget switch", async () => {
    api.listVaultKeys.mockResolvedValue([key])
    api.listKeyPools.mockResolvedValue([{ ...pool, budget: { limit: 10, period: "week" }, budget_used_usd: 2.5 }])
    renderPage(<KeysPoolsPage />)
    const user = userEvent.setup()
    await user.click(await screen.findByRole("button", { name: "Projects using Main" }))
    await user.click(screen.getByRole("button", { name: "Actions for Research" }))
    await user.click(await screen.findByRole("button", { name: "Edit limits" }))
    const dialog = screen.getByRole("dialog", { name: "Edit Tavily limits" })

    const budgetSwitch = within(dialog).getByRole("switch", { name: "Budget" })
    expect(budgetSwitch).toBeChecked()
    await user.click(budgetSwitch)
    // Turning Budget off must not collapse Customize limits out from under the user.
    expect(within(dialog).getByRole("switch", { name: "Budget" })).toBeInTheDocument()
  })

  it("explicitly labels Used by and Rate limit columnheaders so Chromium ignores child HelpTip buttons", async () => {
    api.listVaultKeys.mockResolvedValue([key])
    api.listKeyPools.mockResolvedValue([pool])
    renderPage(<KeysPoolsPage />)
    await screen.findByText("Main")
    const usedBy = screen.getByRole("columnheader", { name: /Used by/ })
    const rateLimit = screen.getByRole("columnheader", { name: /Rate limit/ })
    expect(usedBy.hasAttribute("aria-label") || usedBy.hasAttribute("aria-labelledby")).toBe(true)
    expect(rateLimit.hasAttribute("aria-label") || rateLimit.hasAttribute("aria-labelledby")).toBe(true)
  })

  it("explains an operation the provider does not support", async () => {
    api.listVaultKeys.mockResolvedValue([{ ...key, provider_type: "brave" }])
    api.listVaultProjects.mockResolvedValue([{ id: "p1", name: "Research", available_providers: ["brave"] }])
    renderPage(<KeysPoolsPage />)
    const user = userEvent.setup()
    await user.click(await screen.findByRole("button", { name: "Actions for Main" }))
    await user.click(await screen.findByRole("button", { name: "Share with a project" }))
    expect(screen.queryByRole("checkbox", { name: "Fetch" })).not.toBeInTheDocument()
    expect(screen.getByText("Brave Search has no Fetch")).toBeInTheDocument()
  })

  it("starts the Parallel OAuth flow and polls until connected", async () => {
    api.listVaultKeys.mockResolvedValue([{ ...key, provider_type: "parallel", auth_mode: "oauth" }])
    api.getVaultOAuth.mockResolvedValue({ status: "disconnected" })
    api.startVaultOAuth.mockResolvedValue({ user_code: "ABCD", verification_uri: "https://example.com/", interval: 0.01, expires_in: 60 })
    api.pollVaultOAuth.mockResolvedValue({ status: "connected" })
    renderPage(<KeysPoolsPage />)
    const user = userEvent.setup()
    expect(await screen.findByText("Disconnected")).toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Not used yet" })).toBeInTheDocument()
    expect(screen.getByLabelText("No key rate limit")).toHaveTextContent("—")
    await user.click(await screen.findByRole("button", { name: "Actions for Main" }))
    await user.click(await screen.findByRole("button", { name: "Connect" }))
    expect(within(screen.getByRole("dialog", { name: "Connect Parallel" })).getByTestId("provider-logo-parallel")).toBeInTheDocument()
    expect(await screen.findByText("ABCD")).toBeInTheDocument()
    await waitFor(() => expect(api.pollVaultOAuth).toHaveBeenCalled())
    expect(await screen.findByText("Connected")).toBeInTheDocument()
  })

  it("shows a retryable load alert on non-404 errors and reloads on Retry", async () => {
    api.listVaultKeys.mockRejectedValueOnce(new ApiError(500, "Server error", null))
      .mockResolvedValueOnce([key])
    renderPage(<KeysPoolsPage />)
    expect(await screen.findByRole("alert")).toHaveTextContent("The keys did not load. Try again.")
    const user = userEvent.setup()
    await user.click(screen.getByRole("button", { name: "Retry" }))
    expect(await screen.findByText("Main")).toBeInTheDocument()
  })

  it("deletes and unassigns pools and disconnects OAuth keys with confirmation toasts", async () => {
    const showToast = vi.fn()
    const oauthKey = { ...key, id: "k-oauth", label: "Parallel OAuth", provider_type: "parallel", auth_mode: "oauth" }
    api.listVaultKeys.mockResolvedValue([key, oauthKey])
    api.listKeyPools.mockImplementation((id: string) => Promise.resolve(id === "k1" ? [pool] : []))
    api.getVaultOAuth.mockResolvedValue({ status: "connected" })
    api.deleteKeyPool.mockResolvedValue(undefined)
    api.unassignKeyPool.mockResolvedValue(undefined)
    api.disconnectVaultOAuth.mockResolvedValue(undefined)
    renderPage(<NotificationsContext.Provider value={{ toasts: [], showToast, dismissToast: vi.fn() }}><KeysPoolsPage /></NotificationsContext.Provider>)
    const user = userEvent.setup()

    await user.click(await screen.findByRole("button", { name: "Projects using Main" }))
    await user.click(screen.getByRole("button", { name: "Actions for Research" }))
    await user.click(await screen.findByRole("button", { name: "Delete limits" }))
    await user.click(within(screen.getByRole("dialog", { name: "Delete limits" })).getByRole("button", { name: "Delete limits" }))
    await waitFor(() => expect(api.deleteKeyPool).toHaveBeenCalledWith("pool1"))
    expect(showToast).toHaveBeenCalledWith("Limits deleted", "success")

    await user.click(screen.getByRole("button", { name: "Actions for Research" }))
    await user.click(await screen.findByRole("button", { name: "Remove from project" }))
    await user.click(within(screen.getByRole("dialog", { name: "Remove from Research" })).getByRole("button", { name: "Remove from project" }))
    await waitFor(() => expect(api.unassignKeyPool).toHaveBeenCalledWith("pool1"))
    expect(showToast).toHaveBeenCalledWith("Removed from the project", "success")

    await user.click(screen.getByRole("button", { name: "Actions for Parallel OAuth" }))
    await user.click(await screen.findByRole("button", { name: "Disconnect" }))
    await user.click(within(screen.getByRole("dialog", { name: "Disconnect" })).getByRole("button", { name: "Disconnect" }))
    await waitFor(() => expect(api.disconnectVaultOAuth).toHaveBeenCalledWith("k-oauth"))
    expect(showToast).toHaveBeenCalledWith("Balance disconnected", "success")
  })

  it("keeps the confirmation dialog open with an error when deletion fails", async () => {
    const showToast = vi.fn()
    api.listVaultKeys.mockResolvedValue([key])
    api.listKeyPools.mockResolvedValue([pool])
    api.deleteKeyPool.mockRejectedValue(new ApiError(500, "Failed", null))
    renderPage(<NotificationsContext.Provider value={{ toasts: [], showToast, dismissToast: vi.fn() }}><KeysPoolsPage /></NotificationsContext.Provider>)
    const user = userEvent.setup()

    await user.click(await screen.findByRole("button", { name: "Projects using Main" }))
    await user.click(screen.getByRole("button", { name: "Actions for Research" }))
    await user.click(await screen.findByRole("button", { name: "Delete limits" }))
    const dialog = screen.getByRole("dialog", { name: "Delete limits" })
    await user.click(within(dialog).getByRole("button", { name: "Delete limits" }))
    expect(await within(dialog).findByRole("alert")).toHaveTextContent("The change did not save. Try again")
    expect(showToast).not.toHaveBeenCalled()
  })

  describe("Parallel key and balance in one row", () => {
    const apiKey = { ...key, id: "par", provider_type: "parallel", label: "Parallel key" }
    const balanceKey = { ...apiKey, id: "par-bal", label: "Parallel key balance", auth_mode: "oauth" }
    const renderBalancePage = () => renderPage(<NotificationsContext.Provider value={{ toasts: [], showToast: vi.fn(), dismissToast: vi.fn() }}><KeysPoolsPage /></NotificationsContext.Provider>)

    it("shows one Parallel row with its balance status and balance actions", async () => {
      api.listVaultKeys.mockResolvedValue([apiKey, balanceKey])
      api.getVaultOAuth.mockResolvedValue({ status: "connected" })
      api.disconnectVaultOAuth.mockResolvedValue(undefined)
      renderBalancePage()
      expect(await screen.findByText("Balance connected")).toBeInTheDocument()
      expect(screen.queryByText("Parallel key balance")).toBeNull()
      expect(screen.getAllByRole("button", { name: /^Actions for / })).toHaveLength(1)
      await userEvent.click(screen.getByRole("button", { name: "Actions for Parallel key" }))
      expect(screen.getByText("Share with a project")).toBeInTheDocument()
      await userEvent.click(screen.getByText("Disconnect balance"))
      await userEvent.click(await screen.findByRole("button", { name: "Disconnect" }))
      await waitFor(() => expect(api.disconnectVaultOAuth).toHaveBeenCalledWith("par-bal"))
    })

    it("creates the balance key and starts the connect flow from the API key row", async () => {
      api.listVaultKeys.mockResolvedValue([apiKey])
      api.createVaultKey.mockResolvedValue(balanceKey)
      api.startVaultOAuth.mockReturnValue(new Promise(() => undefined))
      renderBalancePage()
      expect(await screen.findByText("Balance not connected")).toBeInTheDocument()
      await userEvent.click(screen.getByRole("button", { name: "Actions for Parallel key" }))
      await userEvent.click(screen.getByText("Connect balance"))
      expect(await screen.findByRole("dialog", { name: "Connect Parallel" })).toBeInTheDocument()
      expect(api.createVaultKey).toHaveBeenCalledWith(expect.objectContaining({ label: "Parallel key balance", auth_mode: "oauth" }))
      expect(api.startVaultOAuth).toHaveBeenCalledWith("par-bal")
    })

    it("deletes the balance connection with its API key", async () => {
      api.listVaultKeys.mockResolvedValue([apiKey, balanceKey])
      api.getVaultOAuth.mockResolvedValue({ status: "connected" })
      api.deleteVaultKey.mockResolvedValue({ deleted_pools: [] })
      renderBalancePage()
      await userEvent.click(await screen.findByRole("button", { name: "Actions for Parallel key" }))
      await userEvent.click(screen.getByText("Delete key"))
      expect(await screen.findByText("Delete this key and its balance connection")).toBeInTheDocument()
      await userEvent.click(screen.getByRole("button", { name: "Delete key" }))
      await waitFor(() => expect(api.deleteVaultKey).toHaveBeenCalledWith("par-bal"))
      expect(api.deleteVaultKey).toHaveBeenCalledWith("par")
    })

    it("deletes the balance key before the API key so a revocation failure does not trap retry in 404", async () => {
      api.listVaultKeys.mockResolvedValue([apiKey, balanceKey])
      api.getVaultOAuth.mockResolvedValue({ status: "connected" })
      api.deleteVaultKey.mockImplementation((id: string) =>
        id === "par-bal" ? Promise.reject(new ApiError(502, "upstream unavailable", null)) : Promise.resolve({ deleted_pools: [] })
      )
      renderBalancePage()
      await userEvent.click(await screen.findByRole("button", { name: "Actions for Parallel key" }))
      await userEvent.click(screen.getByText("Delete key"))
      await userEvent.click(await screen.findByRole("button", { name: "Delete key" }))
      expect(await screen.findByRole("alert")).toHaveTextContent("The change did not save. Try again")
      expect(api.deleteVaultKey).toHaveBeenCalledWith("par-bal")
      expect(api.deleteVaultKey).not.toHaveBeenCalledWith("par")
    })

    it("ignores a second Connect balance click while balance key creation is already in flight", async () => {
      api.listVaultKeys.mockResolvedValue([apiKey])
      api.createVaultKey.mockReturnValue(new Promise(() => undefined))
      renderBalancePage()
      expect(await screen.findByText("Balance not connected")).toBeInTheDocument()
      await userEvent.click(screen.getByRole("button", { name: "Actions for Parallel key" }))
      await userEvent.click(screen.getByText("Connect balance"))
      await userEvent.click(screen.getByRole("button", { name: "Actions for Parallel key" }))
      await userEvent.click(screen.getByText("Connect balance"))
      expect(api.createVaultKey).toHaveBeenCalledTimes(1)
    })

    it("uses balance-specific confirmation wording when disconnecting a folded balance connection", async () => {
      api.listVaultKeys.mockResolvedValue([apiKey, balanceKey])
      api.getVaultOAuth.mockResolvedValue({ status: "connected" })
      renderBalancePage()
      await userEvent.click(await screen.findByRole("button", { name: "Actions for Parallel key" }))
      await userEvent.click(screen.getByText("Disconnect balance"))
      const dialog = await screen.findByRole("dialog")
      expect(within(dialog).queryByText("Disconnect this key")).toBeNull()
      expect(within(dialog).getByText(/balance/i)).toBeInTheDocument()
    })
  })
})

describe("KeysPoolsPage Parallel balance exits", () => {
  const parallel = { ...key, id: "par", provider_type: "parallel", label: "Prod", pool_count: 0 }

  async function addParallelKey() {
    const showToast = vi.fn()
    renderPage(<NotificationsContext.Provider value={{ toasts: [], showToast, dismissToast: vi.fn() }}><KeysPoolsPage /></NotificationsContext.Provider>)
    const user = userEvent.setup()
    await user.click((await screen.findAllByRole("button", { name: "Add key" }))[0]!)
    const dialog = screen.getByRole("dialog", { name: "Add key" })
    await user.click(within(dialog).getByRole("combobox", { name: "Provider" }))
    await user.click(await screen.findByRole("option", { name: "Parallel" }))
    await user.clear(within(dialog).getByLabelText("Label"))
    await user.type(within(dialog).getByLabelText("Label"), "Prod")
    await user.type(within(dialog).getByLabelText("API key"), "secret")
    await user.click(within(dialog).getByRole("button", { name: "Add key and connect" }))
    return { user, showToast }
  }

  it("toasts text, not the click event, when Connect Parallel is cancelled", async () => {
    api.createVaultKey.mockResolvedValueOnce(parallel).mockResolvedValueOnce({ ...parallel, id: "bal", auth_mode: "oauth" })
    api.startVaultOAuth.mockReturnValue(new Promise(() => {}))
    const { user, showToast } = await addParallelKey()
    await user.click(within(await screen.findByRole("dialog", { name: "Connect Parallel" })).getByRole("button", { name: "Cancel" }))
    expect(showToast).toHaveBeenCalledWith("Key saved", "success")
  })

  it("toasts text, not the click event, when the balance-not-saved notice is dismissed", async () => {
    api.createVaultKey.mockResolvedValueOnce(parallel).mockRejectedValueOnce(new ApiError(500, "boom", null))
    const { user, showToast } = await addParallelKey()
    const notice = await screen.findByRole("dialog", { name: "Parallel balance not connected" })
    expect(within(notice).queryByRole("button", { name: "Cancel" })).toBeNull()
    await user.click(within(notice).getByRole("button", { name: "OK" }))
    expect(showToast).toHaveBeenCalledWith("Key saved", "success")
  })
})

describe("Follow-up repro: Provider keys plain language and delete toast (UX redesign #252/#262/#263)", () => {
  it("does not repeat the project name or say 'Deleted pools' when deleting a key", async () => {
    const showToast = vi.fn()
    api.listVaultKeys.mockResolvedValue([key])
    api.listKeyPools.mockResolvedValue([pool])
    api.listVaultProjects.mockResolvedValue([{ id: "p1", name: "Research", available_providers: ["tavily"] }])
    api.deleteVaultKey.mockResolvedValue({ deleted_pools: [{ id: "pool1", project_id: "p1" }] })
    renderPage(<NotificationsContext.Provider value={{ toasts: [], showToast, dismissToast: vi.fn() }}><KeysPoolsPage /></NotificationsContext.Provider>)
    const user = userEvent.setup()
    await user.click(await screen.findByRole("button", { name: "Actions for Main" }))
    await user.click(await screen.findByRole("button", { name: "Delete key" }))
    await user.click(within(screen.getByRole("dialog", { name: "Delete key Main" })).getByRole("button", { name: "Delete key" }))
    await waitFor(() => expect(showToast).toHaveBeenCalled())
    const message = String(showToast.mock.calls[0]?.[0] ?? "")
    expect(message).not.toContain("Research (Research)")
    expect(message).not.toMatch(/\bpools?\b/i)
  })
})

describe("ScrapeCreators team mapping in KeysPoolsPage", () => {
  const scKey = {
    ...key,
    id: "sc-1",
    provider_type: "scrapecreators",
    label: "SC Primary",
    team_pool_id: "team-a",
    team_pool_label: "Team Alpha",
  }

  it("displays the mapped team tag and shows Team mapping only when canManageTeams is true", async () => {
    api.listVaultKeys.mockResolvedValue([scKey])
    const user = userEvent.setup()

    const { rerender } = renderPage(<KeysPoolsPage canManageTeams={false} />)
    expect(await screen.findByText("Team: Team Alpha")).toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Actions for SC Primary" }))
    expect(screen.queryByRole("button", { name: "Team mapping" })).toBeNull()
    await user.keyboard("{Escape}")

    rerender(
      <MemoryRouter initialEntries={["/account/keys"]}>
        <KeysPoolsPage canManageTeams />
      </MemoryRouter>,
    )
    await user.click(screen.getByRole("button", { name: "Actions for SC Primary" }))
    expect(await screen.findByRole("button", { name: "Team mapping" })).toBeInTheDocument()
  })

  it("shows Disabled by system tag on key rows and non-blocking warnings in Add/Share dialogs when globally off", async () => {
    const { ProvidersContext } = await import("@/domains/providers/state/context")
    api.listVaultKeys.mockResolvedValue([scKey])
    api.listVaultProjects.mockResolvedValue([{ id: "proj-1", name: "Research", available_providers: ["scrapecreators"] }])
    const user = userEvent.setup()
    const catalog = {
      providers: [{
        id: "scrapecreators", name: "ScrapeCreators", description: "", baseUrl: "", authHeaderName: "",
        capabilities: ["search", "fetch"], apiKey: "", enabled: false, enableMask: 6, supportMask: 7,
        globalEnabled: false, searchEnabled: true, fetchEnabled: true, searchRate: "", fetchRate: "",
        healthStatus: "healthy", latencyP95Ms: null, circuitBreaker: "closed", keySource: "configured",
        quota: null,
      }],
      providersLoading: false, providersError: null, canReadControls: true, canEditControls: true,
      refreshProviders: vi.fn(), ensureProvidersLoaded: vi.fn().mockResolvedValue(undefined),
      toggleProvider: vi.fn(), toggleProviderSearch: vi.fn(), toggleProviderFetch: vi.fn(),
      setCircuitBreaker: vi.fn(), testProviderConnection: vi.fn(),
    } as never
    renderPage(
      <ProvidersContext.Provider value={catalog}>
        <KeysPoolsPage canManageTeams />
      </ProvidersContext.Provider>,
    )
    const row = (await screen.findByText("SC Primary")).closest("tr") as HTMLElement
    expect(within(row).getByText("Disabled by system")).toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "Actions for SC Primary" }))
    await user.click(screen.getByRole("button", { name: "Share with a project" }))
    const shareDialog = await screen.findByRole("dialog", { name: "Share ScrapeCreators key with a project" })
    expect(within(shareDialog).getByText(/ScrapeCreators is disabled in Provider catalog/)).toBeInTheDocument()
    expect(within(shareDialog).getByRole("link", { name: "Turn on in System Providers" })).toHaveAttribute("href", "/system/providers")
    expect(within(shareDialog).getByRole("button", { name: "Share key" })).toBeEnabled()
  })
})
