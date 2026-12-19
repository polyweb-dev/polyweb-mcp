import { render, screen, waitFor } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { beforeEach, describe, expect, it, vi } from "vitest"
import type { KeyPool, VaultKey, VaultProject } from "@/domains/vault"
import { ApiError } from "@/shared/api/http"
import { KeylessDefaultsDialog } from "./KeylessDefaultsDialog"
import type { BulkVaultRow } from "../model/bulkPools"

const api = vi.hoisted(() => ({ createVaultKey: vi.fn(), createKeyPool: vi.fn() }))
vi.mock("@/domains/vault", async (importOriginal) => ({ ...await importOriginal<typeof import("@/domains/vault")>(), ...api }))

const projects: VaultProject[] = [
  { id: "p1", name: "Alpha", available_providers: ["keenable", "tavily"] },
]

function vaultKey(overrides: Partial<VaultKey> = {}): VaultKey {
  return {
    id: "key", provider_type: "keenable", label: "Keenable keyless", auth_mode: "keyless",
    status: "active", generation: 1, created_at: "", capacity: null,
    overcommit: true, contention_mode: "equal", pool_count: 0, ...overrides,
  }
}

function keyPool(overrides: Partial<KeyPool> = {}): KeyPool {
  return {
    id: "pool", credential_id: "key", provider_type: "keenable", label: "Keenable",
    project_id: "p1", rate: { limit: null, window_seconds: 60 }, budget: null,
    budget_used_usd: 0, operations: ["search", "fetch"], operation_limits: null, ...overrides,
  }
}

beforeEach(() => {
  vi.resetAllMocks()
  api.createVaultKey.mockImplementation(async (input: { provider_type: string }) =>
    vaultKey({ id: `key-${input.provider_type}`, provider_type: input.provider_type }))
  api.createKeyPool.mockImplementation(async (keyId: string, input: { label: string; project_id: string }) =>
    keyPool({ credential_id: keyId, label: input.label, project_id: input.project_id }))
})

describe("KeylessDefaultsDialog (TASK-000065 AC#2/AC#10)", () => {
  it("creates missing keyless keys and pools with no secret", async () => {
    const user = userEvent.setup()
    const onSaved = vi.fn()
    render(<KeylessDefaultsDialog rows={[]} projects={projects} onClose={vi.fn()} onSaved={onSaved} />)
    expect(screen.queryByLabelText("API key")).not.toBeInTheDocument()
    await user.click(screen.getByRole("combobox", { name: "Project" }))
    await user.click(await screen.findByRole("option", { name: "Alpha" }))
    await user.click(screen.getByRole("button", { name: "Turn on free providers" }))
    await waitFor(() => expect(api.createVaultKey).toHaveBeenCalledTimes(2))
    for (const call of api.createVaultKey.mock.calls) {
      expect(call[0]).toMatchObject({ auth_mode: "keyless" })
      expect(call[0]).not.toHaveProperty("secret")
    }
    expect(api.createVaultKey).toHaveBeenCalledWith(expect.objectContaining({ provider_type: "keenable" }))
    expect(api.createVaultKey).toHaveBeenCalledWith(expect.objectContaining({ provider_type: "tavily" }))
    await waitFor(() => expect(api.createKeyPool).toHaveBeenCalledTimes(2))
    expect(api.createKeyPool).toHaveBeenCalledWith("key-keenable", expect.objectContaining({ project_id: "p1" }))
    expect(api.createKeyPool).toHaveBeenCalledWith("key-tavily", expect.objectContaining({ project_id: "p1" }))
    expect(onSaved).toHaveBeenCalledWith("Free providers ready for Alpha", expect.objectContaining({ complete: true }))
  })

  it("reuses existing keyless keys and skips already assigned pools", async () => {
    const user = userEvent.setup()
    const rows: BulkVaultRow[] = [{
      key: vaultKey({ id: "key-keenable", provider_type: "keenable" }),
      pools: [keyPool({ id: "pool-k", credential_id: "key-keenable", project_id: "p1" })],
    }]
    render(<KeylessDefaultsDialog rows={rows} projects={projects} onClose={vi.fn()} onSaved={vi.fn()} />)
    await user.click(screen.getByRole("combobox", { name: "Project" }))
    await user.click(await screen.findByRole("option", { name: "Alpha" }))
    await user.click(screen.getByRole("button", { name: "Turn on free providers" }))
    await waitFor(() => expect(api.createVaultKey).toHaveBeenCalledTimes(1))
    expect(api.createVaultKey).toHaveBeenCalledWith(expect.objectContaining({ provider_type: "tavily" }))
    expect(screen.getByText("Keenable: already assigned")).toBeInTheDocument()
    expect(api.createKeyPool).toHaveBeenCalledTimes(1)
  })

  it("creates nothing on a second run when everything is assigned", async () => {
    const user = userEvent.setup()
    const rows: BulkVaultRow[] = [
      { key: vaultKey({ id: "key-keenable", provider_type: "keenable" }), pools: [keyPool({ credential_id: "key-keenable" })] },
      { key: vaultKey({ id: "key-tavily", provider_type: "tavily", label: "Tavily keyless" }), pools: [keyPool({ id: "pool-t", credential_id: "key-tavily", provider_type: "tavily", label: "Tavily" })] },
    ]
    render(<KeylessDefaultsDialog rows={rows} projects={projects} onClose={vi.fn()} onSaved={vi.fn()} />)
    await user.click(screen.getByRole("combobox", { name: "Project" }))
    await user.click(await screen.findByRole("option", { name: "Alpha" }))
    await user.click(screen.getByRole("button", { name: "Turn on free providers" }))
    await waitFor(() => expect(screen.getByText("Everything is already assigned. Nothing changed")).toBeInTheDocument())
    expect(api.createVaultKey).not.toHaveBeenCalled()
    expect(api.createKeyPool).not.toHaveBeenCalled()
  })

  it("reuses the created keyless key when its pool save fails, creating each record once on retry", async () => {
    const user = userEvent.setup()
    const onSaved = vi.fn()
    let failedPool = false
    api.createKeyPool.mockImplementation(async (keyId: string, input: { label: string; project_id: string }) => {
      if (!failedPool) {
        failedPool = true
        throw new Error("boom")
      }
      return keyPool({ credential_id: keyId, label: input.label, project_id: input.project_id })
    })
    render(<KeylessDefaultsDialog rows={[]} projects={projects} onClose={vi.fn()} onSaved={onSaved} />)
    await user.click(screen.getByRole("combobox", { name: "Project" }))
    await user.click(await screen.findByRole("option", { name: "Alpha" }))
    await user.click(screen.getByRole("button", { name: "Turn on free providers" }))
    expect(await screen.findByText("Keenable: did not save — try again")).toBeInTheDocument()
    expect(await screen.findByText(/Tavily: set up as/)).toBeInTheDocument()
    // First attempt: keenable key ok, keenable pool fails, tavily key+pool created.
    // Retry: the created keenable key is reused and only its pool is written.
    await user.click(screen.getByRole("button", { name: "Retry remaining" }))
    await waitFor(() => expect(api.createKeyPool).toHaveBeenCalledTimes(3))
    const keenableKeys = api.createVaultKey.mock.calls.filter(([input]) => input.provider_type === "keenable")
    const tavilyKeys = api.createVaultKey.mock.calls.filter(([input]) => input.provider_type === "tavily")
    expect(keenableKeys).toHaveLength(1)
    expect(tavilyKeys).toHaveLength(1)
    expect(await screen.findByText(/Keenable: set up as/)).toBeInTheDocument()
    expect(onSaved).toHaveBeenCalledWith("Free providers ready for Alpha", expect.objectContaining({ complete: true }))
  })

  it("blocks a provider whose pool create is rejected and still provisions the rest", async () => {
    const user = userEvent.setup()
    const onSaved = vi.fn()
    let rejectKeenable = true
    api.createKeyPool.mockImplementation(async (keyId: string, input: { label: string; project_id: string }) => {
      if (keyId === "key-keenable" && rejectKeenable) {
        rejectKeenable = false
        throw new ApiError(409, "a pool with this label already exists", null)
      }
      return keyPool({ credential_id: keyId, provider_type: keyId.replace("key-", ""), label: input.label, project_id: input.project_id })
    })
    render(<KeylessDefaultsDialog rows={[]} projects={projects} onClose={vi.fn()} onSaved={onSaved} />)
    await user.click(screen.getByRole("combobox", { name: "Project" }))
    await user.click(await screen.findByRole("option", { name: "Alpha" }))
    await user.click(screen.getByRole("button", { name: "Turn on free providers" }))
    // The rejected provider is named as blocked; the next provider still gets its pool.
    expect(await screen.findByText("Keenable: conflicts with an existing key or project setting — resolve it from the key row")).toBeInTheDocument()
    expect(await screen.findByText(/Tavily: set up as/)).toBeInTheDocument()
    expect(screen.queryByRole("alert")).not.toBeInTheDocument()
    expect(onSaved).not.toHaveBeenCalled()
    expect(api.createKeyPool).toHaveBeenCalledTimes(2)
    // Dismissing reloads with an accurate summary.
    await user.click(screen.getByRole("button", { name: "Done" }))
    expect(onSaved).toHaveBeenCalledWith("Free providers for Alpha: Set up 1 provider, 1 blocked", expect.objectContaining({ complete: false }))
  })

  it("retries only the blocked provider, reusing its created key and the completed provider", async () => {
    const user = userEvent.setup()
    const onSaved = vi.fn()
    let rejectKeenable = true
    api.createKeyPool.mockImplementation(async (keyId: string, input: { label: string; project_id: string }) => {
      if (keyId === "key-keenable" && rejectKeenable) {
        rejectKeenable = false
        throw new ApiError(409, "a pool with this label already exists", null)
      }
      return keyPool({ credential_id: keyId, provider_type: keyId.replace("key-", ""), label: input.label, project_id: input.project_id })
    })
    render(<KeylessDefaultsDialog rows={[]} projects={projects} onClose={vi.fn()} onSaved={onSaved} />)
    await user.click(screen.getByRole("combobox", { name: "Project" }))
    await user.click(await screen.findByRole("option", { name: "Alpha" }))
    await user.click(screen.getByRole("button", { name: "Turn on free providers" }))
    expect(await screen.findByText(/Tavily: set up as/)).toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Retry remaining" }))
    await waitFor(() => expect(onSaved).toHaveBeenCalledWith("Free providers ready for Alpha", expect.objectContaining({ complete: true })))
    const keys = api.createVaultKey.mock.calls.map(([input]) => input.provider_type)
    expect(keys.filter((type) => type === "keenable")).toHaveLength(1)
    expect(keys.filter((type) => type === "tavily")).toHaveLength(1)
    const pools = api.createKeyPool.mock.calls.map(([keyId]) => keyId)
    expect(pools.filter((id) => id === "key-keenable")).toHaveLength(2)
    expect(pools.filter((id) => id === "key-tavily")).toHaveLength(1)
  })

  it("skips a provider already assigned through a keyed pool without creating a keyless key beside it", async () => {
    const user = userEvent.setup()
    const onSaved = vi.fn()
    const rows: BulkVaultRow[] = [{
      key: vaultKey({ id: "key-tavily", provider_type: "tavily", label: "Tavily key", auth_mode: "api_key" }),
      pools: [keyPool({ id: "pool-t", credential_id: "key-tavily", provider_type: "tavily", label: "Research", project_id: "p1" })],
    }]
    render(<KeylessDefaultsDialog rows={rows} projects={projects} onClose={vi.fn()} onSaved={onSaved} />)
    await user.click(screen.getByRole("combobox", { name: "Project" }))
    await user.click(await screen.findByRole("option", { name: "Alpha" }))
    await user.click(screen.getByRole("button", { name: "Turn on free providers" }))
    await waitFor(() => expect(onSaved).toHaveBeenCalledWith("Free providers for Alpha: Set up 1 provider, 1 already assigned", expect.objectContaining({ complete: true })))
    expect(api.createVaultKey).toHaveBeenCalledTimes(1)
    expect(api.createVaultKey).toHaveBeenCalledWith(expect.objectContaining({ provider_type: "keenable" }))
    expect(api.createKeyPool).toHaveBeenCalledTimes(1)
  })

  it("still creates a distinct keyless default beside an unassigned keyed credential", async () => {
    const user = userEvent.setup()
    const rows: BulkVaultRow[] = [{
      key: vaultKey({ id: "key-tavily", provider_type: "tavily", label: "Tavily key", auth_mode: "api_key" }),
      pools: [keyPool({ id: "pool-t", credential_id: "key-tavily", provider_type: "tavily", label: "Tavily", project_id: null })],
    }]
    render(<KeylessDefaultsDialog rows={rows} projects={projects} onClose={vi.fn()} onSaved={vi.fn()} />)
    await user.click(screen.getByRole("combobox", { name: "Project" }))
    await user.click(await screen.findByRole("option", { name: "Alpha" }))
    await user.click(screen.getByRole("button", { name: "Turn on free providers" }))
    await waitFor(() => expect(api.createVaultKey).toHaveBeenCalledTimes(2))
    expect(api.createVaultKey).toHaveBeenCalledWith(expect.objectContaining({ provider_type: "tavily", auth_mode: "keyless" }))
  })

  it("keeps a blocked provider visible instead of closing after partial success", async () => {
    const user = userEvent.setup()
    const onSaved = vi.fn()
    const rows: BulkVaultRow[] = [
      { key: vaultKey({ id: "k-a", label: "A" }), pools: [] },
      { key: vaultKey({ id: "k-b", label: "B" }), pools: [] },
    ]
    render(<KeylessDefaultsDialog rows={rows} projects={projects} onClose={vi.fn()} onSaved={onSaved} />)
    await user.click(screen.getByRole("combobox", { name: "Project" }))
    await user.click(await screen.findByRole("option", { name: "Alpha" }))
    await user.click(screen.getByRole("button", { name: "Turn on free providers" }))
    expect(await screen.findByText(/Keenable: 2 keyless keys \(A, B\)/)).toBeInTheDocument()
    expect(await screen.findByText(/Tavily: set up as/)).toBeInTheDocument()
    expect(onSaved).not.toHaveBeenCalled()
    await user.click(screen.getByRole("button", { name: "Done" }))
    expect(onSaved).toHaveBeenCalledWith("Free providers for Alpha: Set up 1 provider, 1 blocked", expect.objectContaining({ complete: false }))
  })
})

describe("Follow-up repro: Free providers for a project (UX redesign #252/#262)", () => {
  it("does not display 'No available projects' in the project picker when eligible projects exist", () => {
    render(<KeylessDefaultsDialog rows={[]} projects={projects} onClose={vi.fn()} onSaved={vi.fn()} />)
    expect(screen.getByRole("combobox", { name: "Project" })).not.toHaveTextContent("No available projects")
  })
})
