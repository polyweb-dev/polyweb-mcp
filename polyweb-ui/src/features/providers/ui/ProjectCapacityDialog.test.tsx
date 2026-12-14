import { beforeEach, describe, expect, it, vi } from "vitest"
import { render, screen, waitFor, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import type { ProviderTypeView } from "@/domains/providers"
import { renderAddCapacity } from "@/test/renderAddCapacity"
import { FAKE_PROVIDER_KEY, leakedAnywhere } from "@/test/workspaceHarness"
import { ProjectCapacityDialog } from "./ProjectCapacityDialog"

const api = vi.hoisted(() => ({
  listVaultKeys: vi.fn(), getKeyPool: vi.fn(), createVaultKey: vi.fn(), createKeyPool: vi.fn(),
  updateKeyPool: vi.fn(), startVaultOAuth: vi.fn(), pollVaultOAuth: vi.fn(), listKeyPools: vi.fn(),
  assignKeyPool: vi.fn(), getVaultOAuth: vi.fn(),
}))
vi.mock("@/domains/vault", async (original) => ({ ...await original<typeof import("@/domains/vault")>(), ...api }))

const key = {
  id: "key-1", provider_type: "tavily", label: "Main", auth_mode: "api_key", status: "active",
  generation: 1, created_at: "2026-01-01", capacity: null, overcommit: true, contention_mode: "equal", pool_count: 0,
}

/** Tavily offers keyless access and defaults to it; keyed tests pick API key first. */
async function chooseApiKey(dialog: HTMLElement) {
  await userEvent.click(within(dialog).getByRole("combobox", { name: "Authentication" }))
  await userEvent.click(await screen.findByRole("option", { name: "API key" }))
}

/** The one-dialog key and pool form (the key picker shares its title while keys load). */
async function capacityForm(name: string) {
  await screen.findByLabelText("Label")
  return screen.getByRole("dialog", { name })
}

function open(provider = "tavily", onClose = vi.fn()) {
  return render(<ProjectCapacityDialog renderAddCapacity={renderAddCapacity} projectId="p1" projectName="Alpha" providers={[] as ProviderTypeView[]}
    provider={provider} onClose={onClose} onSaved={vi.fn()} />)
}

beforeEach(() => {
  vi.clearAllMocks()
  api.listVaultKeys.mockResolvedValue([])
  api.createVaultKey.mockResolvedValue(key)
  api.createKeyPool.mockResolvedValue({})
  api.listKeyPools.mockResolvedValue([])
  api.getVaultOAuth.mockResolvedValue({ status: "connected" })
})

describe("ProjectProvidersPage.test.tsx", () => {
describe("ProjectProvidersPage private keys", () => {
  it("opens an existing pool using its credential ID after the key is renamed", async () => {
    api.listVaultKeys.mockResolvedValue([{ ...key, label: "Renamed" }])
    api.getKeyPool.mockResolvedValue({
      id: "pool", credential_id: key.id, provider_type: "tavily", project_id: "p1",
      label: "Alpha", rate: { limit: 60, window_seconds: 60 }, budget: null,
      budget_used_usd: 0, operations: ["search", "fetch"], operation_limits: null,
    })
    render(<ProjectCapacityDialog renderAddCapacity={renderAddCapacity} projectId="p1" projectName="Alpha" providers={[]} onClose={vi.fn()} onSaved={vi.fn()}
      pool={{ pool_id: "pool", label: "Alpha", provider_type: "tavily", key_label: "Old name",
        owner: { user_id: "u1" }, rate: { limit: 60, window_seconds: 60 },
        budget: null, budget_used: 0, operations: ["search", "fetch"] }} />)
    expect(await screen.findByText("Renamed")).toBeInTheDocument()
  })

  it("uses shared provider and key pickers with provider logos", async () => {
    api.listVaultKeys.mockResolvedValue([{ ...key, label: "First" }, { ...key, id: "key-2", label: "Second" }])
    const providers = [
      { providerType: "tavily", name: "Tavily" },
      { providerType: "you", name: "You.com" },
    ] as ProviderTypeView[]
    render(<ProjectCapacityDialog renderAddCapacity={renderAddCapacity} projectId="p1" projectName="Alpha" providers={providers} onClose={vi.fn()} onSaved={vi.fn()} />)
    const dialog = await screen.findByRole("dialog", { name: "Set up Tavily" })
    const provider = within(dialog).getByRole("combobox", { name: "Provider" })
    expect(within(provider).getByTestId("provider-logo-tavily")).toBeInTheDocument()
    await userEvent.click(provider)
    const you = within(dialog).getByRole("option", { name: "You.com" })
    expect(within(you).getByTestId("provider-logo-youcom")).toBeInTheDocument()
    await userEvent.click(within(dialog).getByRole("option", { name: "Tavily" }))
    await userEvent.click(within(dialog).getByRole("combobox", { name: "Key" }))
    await userEvent.click(within(dialog).getByRole("option", { name: "Second" }))
    expect(within(dialog).getByRole("combobox", { name: "Key" })).toHaveTextContent("Second")
    expect(within(dialog).queryByRole("listbox")).toBeNull()
    expect(dialog.querySelector("select")).toBeNull()
  })

  it("saves the key and the pool from one dialog, keeping the key out of DOM, storage and URL", async () => {
    open()
    const dialog = await capacityForm("Set up Tavily")
    await chooseApiKey(dialog)
    const secret = within(dialog).getByLabelText("API key")
    expect(secret).toHaveAttribute("type", "password")
    expect(within(dialog).getByText("Alpha")).toBeInTheDocument()
    expect(within(dialog).queryByLabelText("Pool name")).toBeNull()
    expect(within(dialog).getByRole("checkbox", { name: "Search" })).toBeChecked()
    expect(within(dialog).getByRole("checkbox", { name: "Fetch" })).toBeChecked()
    await userEvent.type(secret, FAKE_PROVIDER_KEY)
    await userEvent.click(within(dialog).getByRole("button", { name: "Turn on Tavily" }))
    await waitFor(() => expect(api.createKeyPool).toHaveBeenCalledWith("key-1", expect.objectContaining({
      project_id: "p1", label: "Alpha", operations: ["search", "fetch"],
    })))
    expect(api.createVaultKey).toHaveBeenCalledWith({ provider_type: "tavily", label: "Tavily key",
      auth_mode: "api_key", secret: FAKE_PROVIDER_KEY, overcommit: true, contention_mode: "equal" })
    expect(leakedAnywhere(FAKE_PROVIDER_KEY)).toEqual([])
  })

  it("clears the key after a failed save and shows no server detail", async () => {
    api.createVaultKey.mockRejectedValue(new Error("secret-value"))
    open()
    const dialog = await capacityForm("Set up Tavily")
    await chooseApiKey(dialog)
    await userEvent.type(within(dialog).getByLabelText("API key"), "secret-value")
    await userEvent.click(within(dialog).getByRole("button", { name: "Turn on Tavily" }))
    await waitFor(() => expect(within(dialog).getAllByRole("alert").map((alert) => alert.textContent)).toEqual(["The key did not save. Try again"]))
    expect(within(dialog).getByLabelText("API key")).toHaveValue("")
    expect(document.body.textContent).not.toContain("secret-value")
    expect(api.createKeyPool).not.toHaveBeenCalled()
  })

  it("sets up Parallel in one dialog: API key, limits, budget and balance connection", async () => {
    api.createVaultKey
      .mockResolvedValueOnce({ ...key, id: "key-1", provider_type: "parallel", label: "Parallel key", auth_mode: "api_key" })
      .mockResolvedValueOnce({ ...key, id: "key-oauth", provider_type: "parallel", label: "Parallel key balance", auth_mode: "oauth" })
    api.startVaultOAuth.mockResolvedValue({ user_code: "ABCD", verification_uri: "https://example.com", interval: 0.01, expires_in: 60 })
    api.pollVaultOAuth.mockResolvedValue({ status: "connected" })
    open("parallel")
    const dialog = await capacityForm("Set up Parallel")
    expect(within(dialog).queryByRole("combobox", { name: "Authentication" })).toBeNull()
    expect(within(dialog).getByRole("checkbox", { name: "Connect your Parallel account to show the balance" })).toBeChecked()
    await userEvent.type(within(dialog).getByLabelText("API key"), FAKE_PROVIDER_KEY)
    await userEvent.click(within(dialog).getByRole("button", { name: "Customize limits" }))
    await userEvent.click(within(dialog).getByRole("switch", { name: "Budget" }))
    await userEvent.type(within(dialog).getByLabelText("Budget (USD)"), "100")
    await userEvent.click(within(dialog).getByRole("button", { name: "Turn on Parallel and connect" }))
    await screen.findByRole("dialog", { name: "Connect Parallel" })
    expect(api.createVaultKey).toHaveBeenNthCalledWith(1, { provider_type: "parallel", label: "Parallel key",
      auth_mode: "api_key", secret: FAKE_PROVIDER_KEY, overcommit: true, contention_mode: "equal" })
    expect(api.createKeyPool).toHaveBeenCalledWith("key-1", expect.objectContaining({
      project_id: "p1", budget: { limit: 100, period: "month" } }))
    expect(api.createVaultKey).toHaveBeenNthCalledWith(2, { provider_type: "parallel", label: "Parallel key balance",
      auth_mode: "oauth", overcommit: true, contention_mode: "equal" })
    expect(api.createKeyPool).toHaveBeenCalledTimes(1)
    expect(api.startVaultOAuth).toHaveBeenCalledWith("key-oauth")
    expect(leakedAnywhere(FAKE_PROVIDER_KEY)).toEqual([])
  })

  it("adds only the Parallel API key and pool when the balance connection is turned off", async () => {
    const onSaved = vi.fn()
    api.createVaultKey.mockResolvedValue({ ...key, id: "key-1", provider_type: "parallel", auth_mode: "api_key" })
    render(<ProjectCapacityDialog renderAddCapacity={renderAddCapacity} projectId="p1" projectName="Alpha" providers={[] as ProviderTypeView[]}
      provider="parallel" onClose={vi.fn()} onSaved={onSaved} />)
    const dialog = await capacityForm("Set up Parallel")
    await userEvent.click(within(dialog).getByRole("checkbox", { name: "Connect your Parallel account to show the balance" }))
    await userEvent.type(within(dialog).getByLabelText("API key"), FAKE_PROVIDER_KEY)
    await userEvent.click(within(dialog).getByRole("button", { name: "Turn on Parallel" }))
    await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1))
    expect(api.createKeyPool).toHaveBeenCalledWith("key-1", expect.anything())
    expect(api.createVaultKey).toHaveBeenCalledTimes(1)
    expect(api.startVaultOAuth).not.toHaveBeenCalled()
  })

  it("never offers the Parallel balance key for a pool", async () => {
    api.listVaultKeys.mockResolvedValue([
      { ...key, id: "key-1", provider_type: "parallel", label: "Parallel key", auth_mode: "api_key" },
      { ...key, id: "key-oauth", provider_type: "parallel", label: "Parallel key balance", auth_mode: "oauth" },
    ])
    open("parallel")
    expect(await screen.findByText("Parallel key")).toBeInTheDocument()
    const pool = screen.getByRole("dialog", { name: "Set up Parallel" })
    expect(within(pool).queryByText("Parallel key balance")).toBeNull()
    await userEvent.click(within(pool).getByRole("button", { name: "Turn on Parallel" }))
    await waitFor(() => expect(api.createKeyPool).toHaveBeenCalledWith("key-1", expect.anything()))
  })

  it("drops a typed key on cancel", async () => {
    const close = vi.fn()
    const view = open("tavily", close)
    const dialog = await capacityForm("Set up Tavily")
    await chooseApiKey(dialog)
    await userEvent.type(within(dialog).getByLabelText("API key"), "secret-value")
    await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }))
    expect(close).toHaveBeenCalled()
    view.unmount()
    expect(document.body.textContent).not.toContain("secret-value")
    expect(api.createVaultKey).not.toHaveBeenCalled()
  })
})
})
