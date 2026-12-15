import { fireEvent, render, screen, waitFor, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { beforeEach, describe, expect, it, vi } from "vitest"
import type { KeyPool, VaultKey, VaultProject } from "@/domains/vault"
import { ApiError } from "@/shared/api/http"
import { PoolCapacityDialog } from "./PoolCapacityDialog"

const api = vi.hoisted(() => ({ createKeyPool: vi.fn(), updateKeyPool: vi.fn(), listKeyPools: vi.fn(), assignKeyPool: vi.fn() }))
vi.mock("@/domains/vault", async (importOriginal) => ({ ...await importOriginal<typeof import("@/domains/vault")>(), ...api }))
vi.mock("@/domains/providers/model/useFreeProvider", () => ({ useFreeProvider: (provider: string) => provider === "tinyfish" }))

const item: VaultKey = {
  id: "key-1",
  provider_type: "tavily",
  label: "Main Tavily",
  auth_mode: "api_key",
  status: "active",
  generation: 1,
  created_at: "",
  capacity: null,
  overcommit: true,
  contention_mode: "equal",
  pool_count: 1,
}

const pool: KeyPool = {
  id: "pool-1",
  credential_id: "key-1",
  provider_type: "tavily",
  label: "Research",
  project_id: "p1",
  rate: { limit: 60, window_seconds: 60 },
  budget: null,
  budget_used_usd: 0,
  operations: ["search", "fetch"],
  operation_limits: null,
}

const projects: VaultProject[] = [
  { id: "p1", name: "Alpha", available_providers: ["tavily"] },
  { id: "p2", name: "Beta", available_providers: ["tavily"] },
]

beforeEach(() => {
  vi.resetAllMocks()
  api.listKeyPools.mockResolvedValue([])
})

describe("PoolCapacityDialog", () => {
  it("blocks saving when the pool name is blank or the enabled budget is empty", async () => {
    const user = userEvent.setup()
    render(<PoolCapacityDialog item={item} pool={{ ...pool, project_id: null }} projects={[]} onClose={vi.fn()} onSaved={vi.fn()} />)
    await user.clear(screen.getByLabelText("Name"))
    await user.click(screen.getByRole("button", { name: "Save changes" }))
    expect(screen.getByRole("alert")).toHaveTextContent("Enter a name and valid limits")
    expect(api.updateKeyPool).not.toHaveBeenCalled()

    await user.type(screen.getByLabelText("Name"), "Research")
    await user.click(screen.getByRole("button", { name: "Customize limits" }))
    await user.click(screen.getByRole("switch", { name: "Budget" }))
    await user.click(screen.getByRole("button", { name: "Save changes" }))
    expect(screen.getByRole("alert")).toHaveTextContent("Enter a name and valid limits")
    expect(api.updateKeyPool).not.toHaveBeenCalled()
  })

  it("blocks saving when a separate operation rate is not a non-negative integer", async () => {
    const user = userEvent.setup()
    render(<PoolCapacityDialog item={item} projects={projects} onClose={vi.fn()} onSaved={vi.fn()} />)
    expect(screen.queryByRole("switch", { name: "Limit Search and Fetch separately" })).toBeNull()
    await user.click(screen.getByRole("button", { name: "Customize limits" }))
    await user.click(screen.getByRole("switch", { name: "Limit Search and Fetch separately" }))
    await user.clear(screen.getByLabelText("Search requests"))
    await user.type(screen.getByLabelText("Search requests"), "1.5")
    fireEvent.submit(screen.getByRole("button", { name: "Share key" }).closest("form")!)
    expect(screen.getByRole("alert")).toHaveTextContent("Enter a name and valid limits")
    expect(api.createKeyPool).not.toHaveBeenCalled()
  })

  it.each([
    [new ApiError(409, "conflict", { detail: { code: "PROJECT_HAS_PROVIDER_POOL", message: "" } }), "This project already uses a key for this provider. Remove it from the project first"],
    [new ApiError(409, "conflict", { detail: { code: "ALLOCATION_INFEASIBLE", message: "" } }), "The limits did not save. The project limits add up to more than the key limit"],
    [new ApiError(500, "server error", null), "The limits did not save. Try again"],
  ])("maps save failure %s to an accessible alert", async (error, expectedMessage) => {
    api.createKeyPool.mockRejectedValue(error)
    const user = userEvent.setup()
    render(<PoolCapacityDialog item={item} projects={projects} onClose={vi.fn()} onSaved={vi.fn()} />)
    await user.click(screen.getByRole("button", { name: "Share key" }))
    expect(await screen.findByRole("alert")).toHaveTextContent(expectedMessage)
  })

  it("creates a pool for a fixed project without showing the project selector", async () => {
    api.createKeyPool.mockResolvedValue(pool)
    const onSaved = vi.fn()
    const user = userEvent.setup()
    render(<PoolCapacityDialog item={item} projects={projects} project={projects[1]} onClose={vi.fn()} onSaved={onSaved} />)
    expect(screen.queryByRole("combobox", { name: "Project" })).not.toBeInTheDocument()
    expect(screen.getByText("Beta")).toBeInTheDocument()
    expect(screen.getByRole("dialog", { name: "Set up Tavily" })).toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Turn on Tavily" }))
    await waitFor(() => expect(api.createKeyPool).toHaveBeenCalledWith("key-1", expect.objectContaining({
      project_id: "p2",
      label: "Beta",
    })))
    expect(onSaved).toHaveBeenCalledTimes(1)
  })

  it("disables creation and explains when no eligible projects exist", () => {
    render(<PoolCapacityDialog item={item} projects={[{ id: "p1", name: "Alpha", available_providers: ["exa"] }]} onClose={vi.fn()} onSaved={vi.fn()} />)
    expect(screen.getByText("You are not the provider owner of a project without this provider")).toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Share key" })).toBeDisabled()
  })

  it("saves directly when removing an operation from an unassigned pool", async () => {
    api.updateKeyPool.mockResolvedValue(pool)
    const onSaved = vi.fn()
    const user = userEvent.setup()
    render(
      <PoolCapacityDialog item={item} pool={{ ...pool, project_id: null }} projects={projects} onClose={vi.fn()} onSaved={onSaved} />,
    )
    await user.click(screen.getByRole("checkbox", { name: "Fetch" }))
    await user.click(screen.getByRole("button", { name: "Save changes" }))
    await waitFor(() => expect(api.updateKeyPool).toHaveBeenCalledWith("pool-1", expect.objectContaining({ operations: ["search"] })))
    expect(onSaved).toHaveBeenCalledTimes(1)
  })

  it("asks for confirmation before removing an operation from an assigned pool and lets the user cancel", async () => {
    const user = userEvent.setup()
    render(<PoolCapacityDialog item={item} pool={pool} projects={projects} onClose={vi.fn()} onSaved={vi.fn()} />)
    await user.click(screen.getByRole("checkbox", { name: "Search" }))
    await user.click(screen.getByRole("button", { name: "Save changes" }))
    const confirmDialog = screen.getByRole("dialog", { name: "Stop Tavily Search" })
    await user.click(within(confirmDialog).getByRole("button", { name: "Cancel" }))
    expect(screen.queryByRole("dialog", { name: "Stop Tavily Search" })).not.toBeInTheDocument()
    expect(api.updateKeyPool).not.toHaveBeenCalled()
  })
})
