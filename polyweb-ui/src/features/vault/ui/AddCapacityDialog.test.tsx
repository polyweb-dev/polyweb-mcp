import { render, screen, waitFor, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { beforeEach, describe, expect, it, vi } from "vitest"
import type { KeyPool, VaultKey } from "@/domains/vault"
import { KEYLESS_AUTH_LABEL } from "@/domains/providers"
import { ApiError } from "@/shared/api/http"
import { AddCapacityDialog } from "./AddCapacityDialog"

const api = vi.hoisted(() => ({
  createVaultKey: vi.fn(), createKeyPool: vi.fn(), updateKeyPool: vi.fn(), listKeyPools: vi.fn(), assignKeyPool: vi.fn(),
  listVaultKeys: vi.fn(), getVaultOAuth: vi.fn(), startVaultOAuth: vi.fn(), pollVaultOAuth: vi.fn(),
}))
vi.mock("@/domains/vault", async (importOriginal) => ({ ...await importOriginal<typeof import("@/domains/vault")>(), ...api }))
vi.mock("@/domains/providers/model/useFreeProvider", () => ({ useFreeProvider: (provider: string) => provider === "tinyfish" }))

const item: VaultKey = {
  id: "key", provider_type: "brave", label: "Main", auth_mode: "api_key", status: "active",
  generation: 1, created_at: "", capacity: null, overcommit: true, contention_mode: "equal", pool_count: 0,
}
const pool: KeyPool = {
  id: "pool", credential_id: "key", provider_type: "brave", label: "Research", project_id: null,
  rate: { limit: 60, window_seconds: 60 }, budget: { limit: 20, period: "month" }, budget_used_usd: 0,
  operations: ["search"], operation_limits: null,
}
beforeEach(() => {
  vi.resetAllMocks()
  api.listKeyPools.mockResolvedValue([])
  api.listVaultKeys.mockResolvedValue([])
})

const conflict = (code: string) => new ApiError(409, "conflict", { detail: { code, message: "conflict" } })
const alpha = { id: "p1", name: "Alpha", available_providers: ["brave", "parallel"] }

describe("AddCapacityDialog", () => {
  it("asks for the key inside the pool form and marks empty required fields", async () => {
    render(<AddCapacityDialog provider="exa" projects={[{ id: "p1", name: "Gamma - Admins only", available_providers: ["exa"] }]}
      onClose={vi.fn()} onSaved={vi.fn()} />)
    const dialog = screen.getByRole("dialog", { name: "Share Exa key with a project" })
    expect(within(dialog).getByText("You have no Exa key yet. Add it here and it is saved with this setup")).toBeInTheDocument()
    await userEvent.click(within(dialog).getByRole("button", { name: "Customize limits" }))
    expect(within(dialog).getByRole("switch", { name: "Budget" })).toBeInTheDocument()
    expect(screen.getByLabelText("Label")).toHaveValue("Exa key")
    await userEvent.clear(screen.getByLabelText("Label"))
    await userEvent.click(screen.getByRole("button", { name: "Share key" }))
    expect(screen.getByLabelText("Label")).toHaveAccessibleDescription("Enter a label")
    expect(screen.getByLabelText("API key")).toHaveAccessibleDescription("Enter the API key")
    expect(api.createVaultKey).not.toHaveBeenCalled()
    expect(api.createKeyPool).not.toHaveBeenCalled()
  })

  it("shows the same duplicate-label error as the account key dialog", async () => {
    api.createVaultKey.mockRejectedValue(new ApiError(409, "duplicate", null))
    render(<AddCapacityDialog provider="exa" projects={[{ id: "p1", name: "Alpha", available_providers: ["exa"] }]} onClose={vi.fn()} onSaved={vi.fn()} />)
    await userEvent.type(screen.getByLabelText("API key"), "secret")
    await userEvent.click(screen.getByRole("button", { name: "Share key" }))
    expect(await screen.findByText("The key did not save. A key with this label exists")).toHaveAttribute("role", "alert")
    expect(api.createKeyPool).not.toHaveBeenCalled()
  })

  it("shows the budget usage below the paired amount and period and saves the pool", async () => {
    const saved = vi.fn()
    render(<AddCapacityDialog item={item} pool={{ ...pool, project_id: "p1" }} projects={[{ id: "p1", name: "Alpha", available_providers: [] }]} onClose={vi.fn()} onSaved={saved} />)
    const dialog = screen.getByRole("dialog", { name: "Edit Brave Search limits" })
    expect(within(dialog).getByText("Alpha")).toBeInTheDocument()
    expect(within(dialog).getByText("Main")).toBeInTheDocument()
    expect(screen.getByLabelText("Budget (USD)")).toHaveValue(20)
    expect(screen.getByRole("combobox", { name: "Budget period" })).toHaveTextContent("Per month")
    expect(screen.getByText("$0.00 of $20.00 this month")).toBeInTheDocument()
    expect(screen.getByText("Calls with no known cost do not count. Resets each period")).toBeInTheDocument()
    expect(screen.queryByRole("button", { name: "Advanced" })).not.toBeInTheDocument()
    expect(screen.getByLabelText("Request rate")).toHaveValue(60)
    expect(screen.getByText("Brave Search has no Fetch")).toBeInTheDocument()
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }))
    await waitFor(() => expect(api.updateKeyPool).toHaveBeenCalledWith("pool", expect.objectContaining({ budget: { limit: 20, period: "month" } })))
    // The page shows the callback's argument as a toast notice, so the saved key must not leak into it.
    await waitFor(() => expect(saved).toHaveBeenCalledWith())
  })

  it.each([null, { limit: 100, window_seconds: 60 }])("preserves an unlimited pool when the key capacity is %s", async (capacity) => {
    render(<AddCapacityDialog item={{ ...item, capacity }} pool={{ ...pool, rate: { limit: null, window_seconds: 60 } }}
      projects={[]} onClose={vi.fn()} onSaved={vi.fn()} />)
    await userEvent.clear(screen.getByLabelText("Name"))
    await userEvent.type(screen.getByLabelText("Name"), "Renamed")
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }))
    await waitFor(() => expect(api.updateKeyPool).toHaveBeenCalledWith("pool", expect.objectContaining({
      label: "Renamed", rate: { limit: null, window_seconds: 60 },
    })))
  })

  it("saves strict zero rate and budget", async () => {
    render(<AddCapacityDialog item={item} pool={{ ...pool, rate: { limit: 0, window_seconds: 60 }, budget: { limit: 0, period: "month" } }}
      projects={[]} onClose={vi.fn()} onSaved={vi.fn()} />)
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }))
    await waitFor(() => expect(api.updateKeyPool).toHaveBeenCalledWith("pool", expect.objectContaining({
      rate: { limit: 0, window_seconds: 60 }, budget: { limit: 0, period: "month" },
    })))
  })

  it("keeps migrated per-operation windows and unlimited values on edit", async () => {
    const limits = { search: { rate_limit: 20, rate_window_seconds: 60 }, fetch: { rate_limit: null, rate_window_seconds: 3600 } }
    render(<AddCapacityDialog item={{ ...item, provider_type: "tavily" }} pool={{ ...pool, provider_type: "tavily",
      operations: ["search", "fetch"], operation_limits: limits }} projects={[]} onClose={vi.fn()} onSaved={vi.fn()} />)
    await userEvent.clear(screen.getByLabelText("Name"))
    await userEvent.type(screen.getByLabelText("Name"), "Renamed")
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }))
    await waitFor(() => expect(api.updateKeyPool).toHaveBeenCalledWith("pool", expect.objectContaining({ operation_limits: limits })))
  })

  it("applies an explicit rate unit change to migrated operation limits", async () => {
    const limits = { search: { rate_limit: 20, rate_window_seconds: 60 }, fetch: { rate_limit: null, rate_window_seconds: 3600 } }
    render(<AddCapacityDialog item={{ ...item, provider_type: "tavily" }} pool={{ ...pool, provider_type: "tavily",
      operations: ["search", "fetch"], operation_limits: limits }} projects={[]} onClose={vi.fn()} onSaved={vi.fn()} />)
    await userEvent.click(screen.getByRole("combobox", { name: "Rate unit" }))
    await userEvent.click(await screen.findByRole("option", { name: "Per hour" }))
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }))
    await waitFor(() => expect(api.updateKeyPool).toHaveBeenCalledWith("pool", expect.objectContaining({
      operation_limits: { search: { rate_limit: 20, rate_window_seconds: 3600 }, fetch: limits.fetch },
    })))
  })

  it.each([false, true])("hides budget controls for a free provider (edit: %s)", async (edit) => {
    render(<AddCapacityDialog item={{ ...item, provider_type: "tinyfish" }} pool={edit ? { ...pool, provider_type: "tinyfish" } : undefined}
      projects={[{ id: "p1", name: "Alpha", available_providers: ["tinyfish"] }]} onClose={vi.fn()} onSaved={vi.fn()} />)
    expect(screen.queryByRole("switch", { name: "Budget" })).not.toBeInTheDocument()
    expect(screen.queryByLabelText("Budget (USD)")).not.toBeInTheDocument()
    expect(screen.queryByRole("progressbar")).not.toBeInTheDocument()
    await userEvent.click(screen.getByRole("button", { name: "Customize limits" }))
    expect(screen.queryByRole("switch", { name: "Budget" })).not.toBeInTheDocument()
    expect(screen.getByRole("switch", { name: "Limit Search and Fetch separately" })).toBeInTheDocument()
    await userEvent.click(screen.getByRole("button", { name: edit ? "Save changes" : "Share key" }))
    await waitFor(() => expect(edit ? api.updateKeyPool : api.createKeyPool).toHaveBeenCalledWith(edit ? "pool" : "key", expect.objectContaining({ budget: null })))
  })

  it("adds the key and creates the pool for the selected project from one dialog", async () => {
    api.createVaultKey.mockResolvedValue({
      id: "key", provider_type: "you", label: "You.com key", auth_mode: "api_key",
      status: "active", capacity: null, overcommit: true, contention_mode: "equal",
    })
    api.createKeyPool.mockResolvedValue({})
    render(<AddCapacityDialog provider="you" projects={[
      { id: "a", name: "Alpha", available_providers: ["you"] },
      { id: "b", name: "Beta", available_providers: ["you"] },
    ]} onClose={vi.fn()} onSaved={vi.fn()} />)
    const user = userEvent.setup()
    const poolDialog = screen.getByRole("dialog", { name: "Share You.com key with a project" })
    expect(within(poolDialog).getByTestId("provider-logo-youcom")).toBeInTheDocument()
    await user.type(within(poolDialog).getByLabelText("API key"), "secret")
    expect(within(poolDialog).queryByLabelText("Name")).not.toBeInTheDocument()
    await user.click(within(poolDialog).getByRole("combobox", { name: "Project" }))
    await user.click(await screen.findByRole("option", { name: "Beta" }))
    await user.click(within(poolDialog).getByRole("button", { name: "Customize limits" }))
    await user.click(within(poolDialog).getByRole("switch", { name: "Budget" }))
    await user.type(within(poolDialog).getByLabelText("Budget (USD)"), "5")
    await user.click(within(poolDialog).getByRole("combobox", { name: "Budget period" }))
    await user.click(await screen.findByRole("option", { name: "Per week" }))
    await user.click(within(poolDialog).getByRole("button", { name: "Share key" }))
    await waitFor(() => expect(api.createKeyPool).toHaveBeenCalledWith("key", expect.objectContaining({
      project_id: "b", label: "Beta", budget: { limit: 5, period: "week" },
    })))
    expect(api.createVaultKey).toHaveBeenCalledWith(expect.objectContaining({ provider_type: "you", secret: "secret" }))
  })

  it("does not create the key twice when the pool save is retried", async () => {
    api.createVaultKey.mockResolvedValue({ ...item, id: "new-key", provider_type: "exa" })
    api.createKeyPool.mockRejectedValueOnce(new Error("boom")).mockResolvedValueOnce({})
    const onSaved = vi.fn()
    render(<AddCapacityDialog provider="exa" projects={[{ id: "p1", name: "Alpha", available_providers: ["exa"] }]} onClose={vi.fn()} onSaved={onSaved} />)
    await userEvent.type(screen.getByLabelText("API key"), "secret")
    await userEvent.click(screen.getByRole("button", { name: "Share key" }))
    expect(await screen.findByRole("alert")).toHaveTextContent("The limits did not save. Try again")
    expect(screen.queryByLabelText("API key")).not.toBeInTheDocument()
    await userEvent.click(screen.getByRole("button", { name: "Share key" }))
    await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1))
    expect(api.createVaultKey).toHaveBeenCalledTimes(1)
    expect(api.createKeyPool).toHaveBeenLastCalledWith("new-key", expect.objectContaining({ project_id: "p1" }))
  })

  describe("AddCapacityDialog keyless key step (TASK-000065 AC#2)", () => {
    it("saves the keyless key step for Keenable without an API key secret", async () => {
      const user = userEvent.setup()
      const onSaved = vi.fn()
      render(<AddCapacityDialog provider="keenable" projects={[{ id: "p1", name: "Alpha", available_providers: ["keenable"] }]}
        onClose={vi.fn()} onSaved={onSaved} />)
      // The catalog always offers an Authentication combobox for Keenable;
      // choose its keyless mode, so the key saves without a secret.
      api.createVaultKey.mockResolvedValue({ ...item, id: "keyless", provider_type: "keenable", auth_mode: "keyless" })
      await user.click(screen.getByRole("combobox", { name: "Authentication" }))
      await user.click(await screen.findByRole("option", { name: KEYLESS_AUTH_LABEL }))
      expect(screen.queryByLabelText("API key")).not.toBeInTheDocument()
      await user.click(screen.getByRole("button", { name: "Share key" }))
      await waitFor(() => expect(api.createVaultKey).toHaveBeenCalledWith(
        expect.objectContaining({ provider_type: "keenable", auth_mode: "keyless" })
      ))
      expect(api.createVaultKey.mock.calls[0]?.[0]).not.toHaveProperty("secret")
      await waitFor(() => expect(api.createKeyPool).toHaveBeenCalledWith("keyless", expect.anything()))
    })
  })

  it("reuses the key's leftover unassigned pool with the same name instead of failing", async () => {
    const onSaved = vi.fn()
    api.listKeyPools.mockResolvedValue([{ ...pool, id: "leftover", label: "Alpha", project_id: null }])
    api.assignKeyPool.mockResolvedValue({})
    render(<AddCapacityDialog item={item} projects={[alpha]} project={alpha} onClose={vi.fn()} onSaved={onSaved} />)
    await userEvent.click(screen.getByRole("button", { name: "Customize limits" }))
    await userEvent.click(screen.getByRole("switch", { name: "Budget" }))
    await userEvent.type(screen.getByLabelText("Budget (USD)"), "50")
    await userEvent.click(screen.getByRole("button", { name: "Turn on Brave Search" }))
    await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1))
    expect(api.updateKeyPool).toHaveBeenCalledWith("leftover", expect.objectContaining({ label: "Alpha", budget: { limit: 50, period: "month" } }))
    expect(api.updateKeyPool.mock.calls[0]?.[1]).not.toHaveProperty("project_id")
    expect(api.assignKeyPool).toHaveBeenCalledWith("leftover", "p1")
    expect(api.createKeyPool).not.toHaveBeenCalled()
  })

  it.each([
    ["POOL_NAME_TAKEN", "The limits did not save. Another project of this key already uses this name"],
    ["PROJECT_HAS_PROVIDER_POOL", "This project already uses a key for this provider. Remove it from the project first"],
    ["ALLOCATION_INFEASIBLE", "The limits did not save. The project limits add up to more than the key limit"],
    ["POOL_CONFLICT", "The limits did not save. They conflict with another project of this key"],
  ])("names the conflict %s instead of guessing", async (code, text) => {
    api.createKeyPool.mockRejectedValue(conflict(code))
    render(<AddCapacityDialog item={item} projects={[alpha]} project={alpha} onClose={vi.fn()} onSaved={vi.fn()} />)
    await userEvent.click(screen.getByRole("button", { name: "Turn on Brave Search" }))
    expect(await screen.findByRole("alert")).toHaveTextContent(text)
  })

  describe("an existing Parallel API key", () => {
    const parallelKey = { ...item, id: "api", provider_type: "parallel", label: "Parallel key" }
    const balanceKey = { ...parallelKey, id: "balance", label: "Parallel key balance", auth_mode: "oauth" }

    it("offers the balance connection with the pool when none exists", async () => {
      api.createVaultKey.mockResolvedValue(balanceKey)
      api.createKeyPool.mockResolvedValue({})
      api.startVaultOAuth.mockReturnValue(new Promise(() => undefined))
      render(<AddCapacityDialog item={parallelKey} projects={[alpha]} project={alpha} onClose={vi.fn()} onSaved={vi.fn()} />)
      const box = await screen.findByRole("checkbox", { name: "Connect your Parallel account to show the balance" })
      expect(box).toBeChecked()
      await userEvent.click(screen.getByRole("button", { name: "Turn on Parallel and connect" }))
      await screen.findByRole("dialog", { name: "Connect Parallel" })
      expect(api.createKeyPool).toHaveBeenCalledWith("api", expect.objectContaining({ project_id: "p1" }))
      expect(api.createVaultKey).toHaveBeenCalledWith(expect.objectContaining({ label: "Parallel key balance", auth_mode: "oauth" }))
      expect(api.startVaultOAuth).toHaveBeenCalledWith("balance")
    })

    it("reconnects a saved balance key that is not connected instead of adding another", async () => {
      api.listVaultKeys.mockResolvedValue([parallelKey, balanceKey])
      api.getVaultOAuth.mockResolvedValue({ status: "disconnected" })
      api.createKeyPool.mockResolvedValue({})
      api.startVaultOAuth.mockReturnValue(new Promise(() => undefined))
      render(<AddCapacityDialog item={parallelKey} projects={[alpha]} project={alpha} onClose={vi.fn()} onSaved={vi.fn()} />)
      await screen.findByRole("checkbox", { name: "Connect your Parallel account to show the balance" })
      await userEvent.click(screen.getByRole("button", { name: "Turn on Parallel and connect" }))
      await screen.findByRole("dialog", { name: "Connect Parallel" })
      expect(api.createVaultKey).not.toHaveBeenCalled()
      expect(api.startVaultOAuth).toHaveBeenCalledWith("balance")
    })

    it("asks nothing more when the balance is already connected", async () => {
      const onSaved = vi.fn()
      api.listVaultKeys.mockResolvedValue([parallelKey, balanceKey])
      api.getVaultOAuth.mockResolvedValue({ status: "connected" })
      api.createKeyPool.mockResolvedValue({})
      render(<AddCapacityDialog item={parallelKey} projects={[alpha]} project={alpha} onClose={vi.fn()} onSaved={onSaved} />)
      await waitFor(() => expect(api.getVaultOAuth).toHaveBeenCalled())
      expect(screen.queryByRole("checkbox", { name: "Connect your Parallel account to show the balance" })).toBeNull()
      await userEvent.click(screen.getByRole("button", { name: "Turn on Parallel" }))
      await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1))
      expect(api.createVaultKey).not.toHaveBeenCalled()
    })

    it("does not silently reuse a leftover unassigned pool that already has spend", async () => {
      api.listKeyPools.mockResolvedValue([{ ...pool, id: "spent-leftover", label: "Alpha", project_id: null, budget_used_usd: 15 }])
      api.assignKeyPool.mockResolvedValue({})
      render(<AddCapacityDialog item={item} projects={[alpha]} project={alpha} onClose={vi.fn()} onSaved={vi.fn()} />)
      await userEvent.click(screen.getByRole("button", { name: "Customize limits" }))
      await userEvent.click(screen.getByRole("switch", { name: "Budget" }))
      await userEvent.type(screen.getByLabelText("Budget (USD)"), "50")
      await userEvent.click(screen.getByRole("button", { name: "Turn on Brave Search" }))
      await waitFor(() => expect(api.listKeyPools).toHaveBeenCalled())
      expect(api.updateKeyPool).not.toHaveBeenCalledWith("spent-leftover", expect.anything())
      expect(api.assignKeyPool).not.toHaveBeenCalledWith("spent-leftover", "p1")
    })

    it("keeps submit disabled while createBalanceKey is still in flight", async () => {
      api.createKeyPool.mockResolvedValue({})
      api.createVaultKey.mockReturnValue(new Promise(() => undefined))
      render(<AddCapacityDialog item={parallelKey} projects={[alpha]} project={alpha} onClose={vi.fn()} onSaved={vi.fn()} />)
      await screen.findByRole("checkbox", { name: "Connect your Parallel account to show the balance" })
      const submit = screen.getByRole("button", { name: "Turn on Parallel and connect" })
      await userEvent.click(submit)
      await waitFor(() => expect(api.createVaultKey).toHaveBeenCalledTimes(1))
      expect(submit).toBeDisabled()
    })

    it("keeps the created key label aligned with the balance key when pool save is retried", async () => {
      api.createVaultKey
        .mockResolvedValueOnce({ ...parallelKey, id: "created-api", label: "Prod Parallel" })
        .mockResolvedValueOnce({ ...balanceKey, id: "created-bal", label: "Prod Parallel balance" })
      api.createKeyPool.mockRejectedValueOnce(new Error("boom")).mockResolvedValueOnce({})
      api.startVaultOAuth.mockReturnValue(new Promise(() => undefined))
      render(<AddCapacityDialog provider="parallel" projects={[alpha]} project={alpha} onClose={vi.fn()} onSaved={vi.fn()} />)
      await userEvent.clear(screen.getByLabelText("Label"))
      await userEvent.type(screen.getByLabelText("Label"), "Prod Parallel")
      await userEvent.type(screen.getByLabelText("API key"), "secret")
      await userEvent.click(screen.getByRole("button", { name: "Turn on Parallel and connect" }))
      expect(await screen.findByRole("alert")).toHaveTextContent("The limits did not save. Try again")
      await userEvent.clear(screen.getByLabelText("Label"))
      await userEvent.type(screen.getByLabelText("Label"), "Edited After Save")
      await userEvent.click(screen.getByRole("button", { name: "Turn on Parallel and connect" }))
      await screen.findByRole("dialog", { name: "Connect Parallel" })
      expect(api.createVaultKey).toHaveBeenNthCalledWith(2, expect.objectContaining({ label: "Prod Parallel balance" }))
    })

    it("recognizes a connected balance key even when an older disconnected one appears first", async () => {
      const stale = { ...balanceKey, id: "stale-bal", label: "Old balance" }
      const live = { ...balanceKey, id: "live-bal", label: "Parallel key balance" }
      api.listVaultKeys.mockResolvedValue([parallelKey, stale, live])
      api.getVaultOAuth.mockImplementation((id: string) =>
        Promise.resolve({ status: id === "live-bal" ? "connected" : "disconnected" })
      )
      render(<AddCapacityDialog item={parallelKey} projects={[alpha]} project={alpha} onClose={vi.fn()} onSaved={vi.fn()} />)
      await waitFor(() => expect(api.getVaultOAuth).toHaveBeenCalled())
      expect(screen.queryByRole("checkbox", { name: "Connect your Parallel account to show the balance" })).toBeNull()
    })
  })
})
