import { beforeEach, describe, expect, it, vi } from "vitest"
import { render, screen, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { MemoryRouter } from "react-router"
import type { ProjectOrder } from "@/domains/routing"
import type { ProjectPool, ProviderOwner } from "@/domains/projects"
import type { ProviderTypeView } from "@/domains/providers"
import { ApiError } from "@/shared/api/http"
import type { ScopedResource } from "@/shared/lib/useScopedResource"
import type { ProjectProvidersController } from "../model/useProjectProvidersController"
import { ProjectProvidersContent } from "./ProjectProvidersContent"

const mocks = vi.hoisted(() => ({ get: vi.fn(), put: vi.fn(), toast: vi.fn() }))

vi.mock("@/domains/routing", () => ({ getProjectOrder: mocks.get, putProjectOrder: mocks.put }))
vi.mock("@/shared/notifications/useNotifications", () => ({ useNotifications: () => ({ showToast: mocks.toast }) }))

function emptyOrder(): ProjectOrder {
  const operation = { strategy: "lowest_cost" as const, providers: [], hasSavedCustom: false, notAllowed: [] }
  return { revision: 1, search: { ...operation }, fetch: { ...operation } }
}

function twoProviderOrder(): ProjectOrder {
  return {
    revision: 1,
    search: {
      strategy: "custom",
      providers: [
        { provider: "tavily", name: "Tavily", keyless: false, callCostUsd: null },
        { provider: "brave", name: "Brave Search", keyless: false, callCostUsd: null },
      ],
      hasSavedCustom: true,
      notAllowed: [],
    },
    fetch: { strategy: "lowest_cost", providers: [], hasSavedCustom: false, notAllowed: [] },
  }
}

function makeProvider(providerType: string, name: string): ProviderTypeView {
  return {
    providerType,
    name,
    keyless: false,
    capability: ["search", "fetch"],
    killSwitch: false,
    systemEnabledOperations: ["search", "fetch"],
    credentials: [],
    bindings: [],
    effectiveOperations: ["search", "fetch"],
  }
}

function makePool(overrides: Partial<ProjectPool> & { pool_id: string; provider_type: string; label: string }): ProjectPool {
  return {
    key_label: `${overrides.label} key`,
    owner: { user_id: "u1" },
    rate: { limit: 60, window_seconds: 60 },
    budget: null,
    budget_used: 0,
    operations: ["search", "fetch"],
    ...overrides,
  }
}

function ready<T>(data: T): ScopedResource<T> {
  return { status: "ready", data, reload: vi.fn() }
}

function loading<T>(): ScopedResource<T> {
  return { status: "loading", reload: vi.fn() }
}

function failed<T>(error: unknown): ScopedResource<T> {
  return { status: "error", error, reload: vi.fn() }
}

interface RenderOverrides {
  view?: ProjectProvidersController["view"]
  owner?: ScopedResource<ProviderOwner | null>
  pools?: ScopedResource<ProjectPool[]>
  missing?: ProviderTypeView[]
  isOwner?: boolean
  canConfigure?: boolean
  canEditSystem?: boolean
  reload?: () => void
  add?: (provider?: string) => void
  edit?: (pool: ProjectPool) => void
  unassign?: (pool: ProjectPool) => void
  changeOperation?: (pool: ProjectPool, operation: "search" | "fetch", enabled: boolean) => void
  operationPending?: boolean
}

function renderContent(overrides: RenderOverrides = {}) {
  const callbacks = {
    reload: overrides.reload ?? vi.fn(),
    add: overrides.add ?? vi.fn(),
    edit: overrides.edit ?? vi.fn(),
    unassign: overrides.unassign ?? vi.fn(),
    changeOperation: overrides.changeOperation ?? vi.fn(),
  }
  const controller: ProjectProvidersController = {
    view: overrides.view ?? ready({ providers: [makeProvider("tavily", "Tavily")] }),
    reloadAll: vi.fn(),
  }
  render(
    <MemoryRouter>
      <ProjectProvidersContent
        projectId="project"
        revision={0}
        controller={controller}
        owner={overrides.owner ?? ready(null)}
        pools={overrides.pools ?? ready([makePool({ pool_id: "pool-1", provider_type: "tavily", label: "Tavily pool" })])}
        missing={overrides.missing ?? []}
        isOwner={overrides.isOwner ?? false}
        canConfigure={overrides.canConfigure ?? true}
        canEditSystem={overrides.canEditSystem ?? false}
        reload={callbacks.reload}
        add={callbacks.add}
        edit={callbacks.edit}
        unassign={callbacks.unassign}
        changeOperation={callbacks.changeOperation}
        operationPending={overrides.operationPending ?? false}
      />
    </MemoryRouter>
  )
  return callbacks
}

beforeEach(() => {
  vi.clearAllMocks()
  mocks.get.mockResolvedValue(emptyOrder())
})

describe("ProjectProvidersContent loading and error states", () => {
  it("shows loading status while providers view is loading", () => {
    renderContent({ view: loading() })
    expect(screen.getByRole("status")).toHaveTextContent("Loading providers…")
  })

  it("shows loading status while pools resource is loading", () => {
    renderContent({ pools: loading() })
    expect(screen.getByRole("status")).toHaveTextContent("Loading providers…")
  })

  it("shows unavailable message on 404 error from providers view and retries on click", async () => {
    const user = userEvent.setup()
    const { reload } = renderContent({ view: failed(new ApiError(404, "not found", null)) })
    expect(screen.getByRole("alert")).toHaveTextContent("Provider capacity is not available yet")
    await user.click(screen.getByRole("button", { name: "Retry" }))
    expect(reload).toHaveBeenCalledOnce()
  })

  it("shows generic load error on non-404 ApiError or pools error and retries on click", async () => {
    const user = userEvent.setup()
    const { reload } = renderContent({ pools: failed(new ApiError(500, "boom", null)) })
    expect(screen.getByRole("alert")).toHaveTextContent("Providers and capacity could not be loaded")
    await user.click(screen.getByRole("button", { name: "Retry" }))
    expect(reload).toHaveBeenCalledOnce()
  })
})

describe("ProjectProvidersContent owner contact wiring", () => {
  it("wires the owner display name into the empty order Ask line, without an email", async () => {
    renderContent({ owner: ready({ user_id: "u1", username: "ada", first_name: "Ada", last_name: "Lovelace" }) })

    expect(await screen.findByText(/Ask Ada Lovelace to allow Search/)).toBeInTheDocument()
    expect(screen.queryByText(/@/)).not.toBeInTheDocument()
  })

  it("asks the generic provider owner, never an email, for a nameless owner payload", async () => {
    renderContent({ owner: ready({ user_id: "u1", email: "lead@example.com" } as ProviderOwner) })

    expect(await screen.findByText(/Ask the provider owner to allow Search/)).toBeInTheDocument()
    expect(screen.queryByText(/lead@example\.com/)).not.toBeInTheDocument()
  })

  it("falls back to generic provider owner when owner resource is not ready", async () => {
    renderContent({ owner: loading() })

    expect(await screen.findByText(/Ask the provider owner to allow Search/)).toBeInTheDocument()
  })
})

describe("ProjectProvidersContent ready owner and non-owner interactions", () => {
  it("renders matching pools and toggles the right pool operation for owners", async () => {
    const user = userEvent.setup()
    mocks.get.mockResolvedValue(twoProviderOrder())
    const tavilyPool = makePool({ pool_id: "pool-t", provider_type: "tavily", label: "Tavily pool", rate: { limit: 60, window_seconds: 60 } })
    const bravePool = makePool({ pool_id: "pool-b", provider_type: "brave", label: "Brave pool", rate: { limit: 15, window_seconds: 60 } })
    const { changeOperation } = renderContent({
      view: ready({ providers: [makeProvider("tavily", "Tavily"), makeProvider("brave", "Brave Search")] }),
      pools: ready([tavilyPool, bravePool]),
      isOwner: true,
    })

    const table = await screen.findByRole("table", { name: "Search provider order" })
    const rows = within(table).getAllByRole("row")
    // Header + 2 provider rows; Brave row shows its own 15/min rate, not Tavily's 60/min.
    expect(rows[1]).toHaveTextContent("60/min")
    expect(rows[2]).toHaveTextContent("15/min")

    await user.click(screen.getByRole("switch", { name: "Use Brave Search for Search" }))
    expect(changeOperation).toHaveBeenCalledWith(bravePool, "search", false)
  })

  it("invokes edit from the owner row menu for the matching pool", async () => {
    const user = userEvent.setup()
    mocks.get.mockResolvedValue(twoProviderOrder())
    const tavilyPool = makePool({ pool_id: "pool-t", provider_type: "tavily", label: "Tavily pool" })
    const bravePool = makePool({ pool_id: "pool-b", provider_type: "brave", label: "Brave pool" })
    const { edit } = renderContent({
      view: ready({ providers: [makeProvider("tavily", "Tavily"), makeProvider("brave", "Brave Search")] }),
      pools: ready([tavilyPool, bravePool]),
      isOwner: true,
    })

    await screen.findByRole("table", { name: "Search provider order" })
    await user.click(screen.getByRole("button", { name: "Actions for Brave Search" }))
    await user.click(screen.getByRole("button", { name: "Edit limits" }))
    expect(edit).toHaveBeenCalledWith(bravePool)
  })

  it("invokes destructive unassign from the owner row menu for the matching pool", async () => {
    const user = userEvent.setup()
    mocks.get.mockResolvedValue(twoProviderOrder())
    const tavilyPool = makePool({ pool_id: "pool-t", provider_type: "tavily", label: "Tavily pool" })
    const bravePool = makePool({ pool_id: "pool-b", provider_type: "brave", label: "Brave pool" })
    const { unassign } = renderContent({
      view: ready({ providers: [makeProvider("tavily", "Tavily"), makeProvider("brave", "Brave Search")] }),
      pools: ready([tavilyPool, bravePool]),
      isOwner: true,
    })

    await screen.findByRole("table", { name: "Search provider order" })
    await user.click(screen.getByRole("button", { name: "Actions for Brave Search" }))
    const unassignButton = screen.getByRole("button", { name: "Remove from project" })
    expect(unassignButton.className).toContain("danger")
    await user.click(unassignButton)
    expect(unassign).toHaveBeenCalledWith(bravePool)
  })

  it("omits row action menus for non-owners", async () => {
    mocks.get.mockResolvedValue(twoProviderOrder())
    renderContent({
      view: ready({ providers: [makeProvider("tavily", "Tavily"), makeProvider("brave", "Brave Search")] }),
      pools: ready([makePool({ pool_id: "pool-t", provider_type: "tavily", label: "Tavily pool" })]),
      isOwner: false,
    })

    await screen.findByRole("table", { name: "Search provider order" })
    expect(screen.queryByRole("button", { name: /Actions for/ })).toBeNull()
  })

  it("omits row action menus for providers without an assigned pool", async () => {
    mocks.get.mockResolvedValue(twoProviderOrder())
    renderContent({
      view: ready({ providers: [makeProvider("tavily", "Tavily"), makeProvider("brave", "Brave Search")] }),
      pools: ready([makePool({ pool_id: "pool-t", provider_type: "tavily", label: "Tavily pool" })]),
      isOwner: true,
    })

    await screen.findByRole("table", { name: "Search provider order" })
    expect(screen.getByRole("button", { name: "Actions for Tavily" })).toBeInTheDocument()
    expect(screen.queryByRole("button", { name: "Actions for Brave Search" })).toBeNull()
  })

  it("offers Add capacity in the order banner only when missing providers exist", async () => {
    const user = userEvent.setup()
    const exa = makeProvider("exa", "Exa")
    const { add } = renderContent({
      view: ready({ providers: [exa] }),
      pools: ready([]),
      missing: [exa],
      isOwner: true,
    })

    await screen.findByText("No provider can serve Search in this project")
    const statusBanner = screen.getByRole("status")
    const bannerAdd = within(statusBanner).getByRole("button", { name: "Add capacity" })
    await user.click(bannerAdd)
    expect(add).toHaveBeenCalledWith()

    await user.click(screen.getByRole("button", { name: "Add capacity for Exa" }))
    expect(add).toHaveBeenCalledWith("exa")
  })

  it("hides Add capacity in the order banner when no missing providers remain", async () => {
    renderContent({
      view: ready({ providers: [makeProvider("tavily", "Tavily")] }),
      pools: ready([]),
      missing: [],
      isOwner: true,
    })

    await screen.findByText("No provider can serve Search in this project")
    const statusBanner = screen.getByRole("status")
    expect(within(statusBanner).queryByRole("button", { name: "Add capacity" })).toBeNull()
  })
})

describe("ProjectProvidersContent empty state", () => {
  it("shows owner empty state when both providers and pools are empty", async () => {
    renderContent({
      view: ready({ providers: [] }),
      pools: ready([]),
      isOwner: true,
    })

    expect(await screen.findByText("No providers yet")).toBeInTheDocument()
    expect(screen.getByText("Add provider capacity to use providers")).toBeInTheDocument()
  })

  it("shows non-owner empty state naming the owner when available", async () => {
    renderContent({
      view: ready({ providers: [] }),
      pools: ready([]),
      owner: ready({ user_id: "u1", first_name: "Ada", last_name: "Lovelace" }),
      isOwner: false,
    })

    expect(await screen.findByText("No providers yet")).toBeInTheDocument()
    expect(screen.getByText("No provider has capacity yet. Ask Ada Lovelace to add it")).toBeInTheDocument()
  })

  it("shows generic owner fallback in empty state when owner is null", async () => {
    renderContent({
      view: ready({ providers: [] }),
      pools: ready([]),
      owner: ready(null),
      isOwner: false,
    })

    expect(await screen.findByText("No providers yet")).toBeInTheDocument()
    expect(screen.getByText("No provider has capacity yet. Ask the provider owner to add it")).toBeInTheDocument()
  })

  it("does not show No providers yet when either providers or pools is non-empty", async () => {
    renderContent({
      view: ready({ providers: [] }),
      pools: ready([makePool({ pool_id: "p1", provider_type: "tavily", label: "Tavily pool" })]),
      isOwner: true,
    })

    await screen.findByText("No provider can serve Search in this project")
    expect(screen.queryByText("No providers yet")).toBeNull()
  })
})
