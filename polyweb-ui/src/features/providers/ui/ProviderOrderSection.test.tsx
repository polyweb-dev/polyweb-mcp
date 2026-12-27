import { beforeEach, describe, expect, it, vi } from "vitest"
import { fireEvent, render as renderComponent, screen, waitFor, within } from "@testing-library/react"
import type { ReactNode } from "react"
import { Link, MemoryRouter, useLocation } from "react-router"
import userEvent from "@testing-library/user-event"
import type { ProjectOrder } from "@/domains/routing"
import { ApiError } from "@/shared/api/http"
import { ProviderOrderSection } from "./ProviderOrderSection"
import type { ProviderOrderContext } from "./ProviderOrderSection"

const mocks = vi.hoisted(() => ({ get: vi.fn(), put: vi.fn(), toast: vi.fn() }))
const render = (ui: ReactNode) => renderComponent(ui, { wrapper: MemoryRouter })

function LocationProbe() {
  const location = useLocation()
  return <><output aria-label="Current query">{location.search}</output><Link to="?operation=fetch">Open Fetch order</Link></>
}
vi.mock("@/domains/routing", () => ({ getProjectOrder: mocks.get, putProjectOrder: mocks.put }))
vi.mock("@/shared/notifications/useNotifications", () => ({ useNotifications: () => ({ showToast: mocks.toast }) }))

function document(): ProjectOrder {
  return {
    revision: 1,
    search: {
      strategy: "lowest_cost", hasSavedCustom: false, notAllowed: ["brave"],
      providers: [
        { provider: "tavily", name: "Tavily", callCostUsd: "0.0076", keyless: false },
        { provider: "exa", name: "Exa", callCostUsd: null, keyless: false },
      ],
    },
    fetch: {
      strategy: "lowest_cost", hasSavedCustom: false, notAllowed: [],
      providers: [{ provider: "exa", name: "Exa", callCostUsd: 0, keyless: false }],
    },
  }
}

function context(overrides: Partial<ProviderOrderContext> = {}): ProviderOrderContext {
  return {
    projectId: "project", providers: ["tavily", "exa"].map((providerType) => ({
      providerType, name: providerType, keyless: providerType === "tavily", capability: ["search", "fetch"],
      callCostUsd: { search: providerType === "tavily" ? "0.0076" : null, fetch: 0 },
      keylessCallCostUsd: providerType === "tavily" ? { search: 0, fetch: 0 } : {},
      killSwitch: false, systemEnabledOperations: ["search", "fetch"], available: true, enabled: true,
      credentials: [], bindings: [], effectiveOperations: ["search", "fetch"],
    })), canConfigure: true,
    ...overrides,
  }
}

async function selectOption(label: string) {
  const user = userEvent.setup()
  await user.click(screen.getByRole("combobox", { name: "Order by" }))
  await user.click(screen.getByRole("option", { name: new RegExp(label) }))
}

beforeEach(() => {
  vi.clearAllMocks()
  mocks.get.mockResolvedValue(document())
})

describe("Provider order section", () => {
  it.each(["", "?operation=invalid", "?operation=search", "?operation=fetch"])("selects the tab from %s and syncs the query on changes", async (query) => {
    renderComponent(<><ProviderOrderSection context={context()} /><LocationProbe /></>, {
      wrapper: ({ children }) => <MemoryRouter initialEntries={[`/p/project/providers${query}`]}>{children}</MemoryRouter>,
    })
    const initialTab = query === "?operation=fetch" ? "Fetch 1" : "Search 2"
    expect(await screen.findByRole("tab", { name: initialTab })).toHaveAttribute("aria-selected", "true")
    await userEvent.click(screen.getByRole("tab", { name: "Search 2" }))
    await userEvent.click(screen.getByRole("tab", { name: "Fetch 1" }))
    expect(screen.getByLabelText("Current query")).toHaveTextContent("?operation=fetch")
    await userEvent.click(screen.getByRole("tab", { name: "Search 2" }))
    expect(screen.getByLabelText("Current query")).toHaveTextContent("?operation=search")
    await userEvent.click(screen.getByRole("link", { name: "Open Fetch order" }))
    expect(screen.getByRole("tab", { name: "Fetch 1" })).toHaveAttribute("aria-selected", "true")
  })

  it("shows keyless tags and free capacity instead of a pool name", async () => {
    const order = document()
    order.search.providers[0] = { provider: "tavily", name: "Tavily", callCostUsd: 0, keyless: true }
    mocks.get.mockResolvedValue(order)
    render(<ProviderOrderSection context={context({ renderPool: () => "Pool name" })} />)
    const table = await screen.findByRole("table", { name: "Search provider order" })
    expect(table.parentElement).toHaveClass("relative", "overflow-x-auto")
    const row = within(table).getByText("Tavily").closest("tr")
    if (!row) throw new Error("Missing Tavily row")
    expect(within(row).getByText("No key needed")).toBeInTheDocument()
    expect(within(row).getAllByRole("cell")[2]).toHaveTextContent("—")
    expect(within(row).queryByText("Pool name")).toBeNull()
    expect(within(table).getByText("Pool name")).toBeInTheDocument()
  })

  it("shows separate tabs, costs and providers excluded by their pools", async () => {
    render(<ProviderOrderSection context={context()} />)
    expect(await screen.findByRole("tab", { name: "Search 2" })).toBeInTheDocument()
    expect(screen.getByText("$0.0076")).toBeInTheDocument()
    // A provider the project excludes is an unranked row of the same table now,
    // not a sentence below it, so its switch lines up with every other one.
    const table = await screen.findByRole("table", { name: "Search provider order" })
    const excluded = within(table).getByText("Brave Search").closest("tr")
    if (!excluded) throw new Error("Missing Brave Search row")
    expect(within(excluded).getAllByRole("cell")[0]).toHaveTextContent("—")
    expect(within(excluded).getByLabelText("Not in dispatch order")).toBeInTheDocument()
    expect(excluded).toHaveTextContent("This project does not allow Search for it")
    await userEvent.click(screen.getByRole("tab", { name: "Fetch 1" }))
    expect(screen.getByText("Free")).toBeInTheDocument()
    expect(screen.queryByText(/does not allow Fetch for it/)).not.toBeInTheDocument()
  })

  it("saves a preset and undoes it", async () => {
    const changed = document()
    changed.search.strategy = "free_first"
    mocks.put.mockResolvedValueOnce(changed).mockResolvedValueOnce(document())
    render(<ProviderOrderSection context={context()} />)
    await screen.findByRole("tab", { name: "Search 2" })
    await selectOption("Free first")
    await screen.findByRole("button", { name: "Undo" })
    expect(screen.queryByText(/Order set by/)).toBeNull()
    expect(mocks.put).toHaveBeenNthCalledWith(1, "project", "search", { strategy: "free_first" })
    await userEvent.click(screen.getByRole("button", { name: "Undo" }))
    await waitFor(() => expect(mocks.put).toHaveBeenNthCalledWith(2, "project", "search", { strategy: "lowest_cost" }))
  })

  it("saves an arrow move as a full custom order", async () => {
    const changed = document()
    changed.search.strategy = "custom"
    changed.search.hasSavedCustom = true
    changed.search.providers.reverse()
    mocks.put.mockResolvedValue(changed)
    render(<ProviderOrderSection context={context()} />)
    await userEvent.click(await screen.findByRole("button", { name: "Move Exa priority up" }))
    await waitFor(() => expect(mocks.put).toHaveBeenCalledWith("project", "search", { strategy: "custom", order: ["exa", "tavily"] }))
    expect(await screen.findByRole("combobox", { name: "Order by" })).toHaveTextContent("Custom")
    await userEvent.click(screen.getByRole("button", { name: "Undo" }))
    await waitFor(() => expect(mocks.put).toHaveBeenLastCalledWith("project", "search", { strategy: "lowest_cost" }))
  })

  it("undoes a preset back to the saved custom order", async () => {
    const custom = document()
    custom.search.strategy = "custom"
    custom.search.hasSavedCustom = true
    custom.search.providers.reverse()
    mocks.get.mockResolvedValue(custom)
    const preset = document()
    preset.search.strategy = "free_first"
    mocks.put.mockResolvedValueOnce(preset).mockResolvedValueOnce(custom)
    render(<ProviderOrderSection context={context()} />)
    await screen.findByRole("tab", { name: "Search 2" })
    await selectOption("Free first")
    await userEvent.click(await screen.findByRole("button", { name: "Undo" }))
    await waitFor(() => expect(mocks.put).toHaveBeenLastCalledWith("project", "search", { strategy: "custom", order: ["exa", "tavily"] }))
  })

  it("clears inline Undo when a membership reload increments revision", async () => {
    const changed = document()
    changed.search.strategy = "custom"
    changed.search.hasSavedCustom = true
    changed.search.providers.reverse()
    mocks.put.mockResolvedValueOnce(changed)
    const view = render(<ProviderOrderSection context={context({ revision: 0 })} />)
    await userEvent.click(await screen.findByRole("button", { name: "Move Exa priority up" }))
    expect(await screen.findByRole("button", { name: "Undo" })).toBeInTheDocument()

    // Membership changed (e.g., pool unassigned or operation toggled); old order is now stale (409).
    const reloaded = document()
    reloaded.revision = 2
    reloaded.search.providers = reloaded.search.providers.slice(0, 1)
    mocks.get.mockResolvedValueOnce(reloaded)
    view.rerender(<ProviderOrderSection context={context({ revision: 1 })} />)
    await waitFor(() => expect(mocks.get).toHaveBeenCalledTimes(2))
    expect(screen.queryByRole("button", { name: "Undo" })).not.toBeInTheDocument()
  })

  it("saves a drag as a full custom order", async () => {
    mocks.put.mockResolvedValue(document())
    render(<ProviderOrderSection context={context()} />)
    const grip = await screen.findByLabelText("Drag Exa to change priority")
    const rows = screen.getByRole("table", { name: "Search provider order" })
    const target = within(rows).getByText("Tavily").closest("tr")
    const dataTransfer = { setData: vi.fn(), effectAllowed: "", dropEffect: "" }
    fireEvent.dragStart(grip, { dataTransfer })
    if (!target) throw new Error("Missing target row")
    fireEvent.dragOver(target, { dataTransfer })
    fireEvent.drop(target, { dataTransfer })
    await waitFor(() => expect(mocks.put).toHaveBeenCalledWith("project", "search", { strategy: "custom", order: ["exa", "tavily"] }))
  })

  it("reloads after a conflict", async () => {
    mocks.put.mockRejectedValue(new ApiError(409, "stale", null))
    render(<ProviderOrderSection context={context()} />)
    await screen.findByRole("tab", { name: "Search 2" })
    await selectOption("Free first")
    await waitFor(() => expect(mocks.get).toHaveBeenCalledTimes(2))
    expect(mocks.toast).toHaveBeenCalledWith("The providers changed. The list is reloaded.", "error")
  })

  it("retries a failed load", async () => {
    mocks.get.mockRejectedValueOnce(new Error("offline")).mockResolvedValueOnce(document())
    render(<ProviderOrderSection context={context()} />)
    expect(await screen.findByRole("alert")).toHaveTextContent("Cannot load the provider order")
    await userEvent.click(screen.getByRole("button", { name: "Retry" }))
    expect(await screen.findByRole("tab", { name: "Search 2" })).toBeInTheDocument()
  })

  it("shows a save error without changing the order", async () => {
    mocks.put.mockRejectedValue(new ApiError(500, "Offline", null))
    render(<ProviderOrderSection context={context()} />)
    await screen.findByRole("tab", { name: "Search 2" })
    await selectOption("Free first")
    await waitFor(() => expect(mocks.toast).toHaveBeenCalledWith("The server did not save the order. Offline", "error"))
    expect(screen.getByRole("combobox", { name: "Order by" })).toHaveTextContent("Lowest cost")
  })

  it("restores a saved custom order without sending a list", async () => {
    const saved = document()
    saved.search.hasSavedCustom = true
    mocks.get.mockResolvedValue(saved)
    mocks.put.mockResolvedValue({ ...saved, search: { ...saved.search, strategy: "custom" } })
    render(<ProviderOrderSection context={context()} />)
    await screen.findByRole("tab", { name: "Search 2" })
    await selectOption("Custom")
    await waitFor(() => expect(mocks.put).toHaveBeenCalledWith("project", "search", { strategy: "custom" }))
  })

  it("disables editing for a read-only user", async () => {
    render(<ProviderOrderSection context={context({ canConfigure: false })} />)
    expect(await screen.findByText("Order: Lowest cost")).toBeInTheDocument()
    expect(screen.queryByRole("combobox", { name: "Order by" })).toBeNull()
    expect(screen.queryByRole("button", { name: /priority up/ })).not.toBeInTheDocument()
    expect(screen.queryByLabelText(/Drag .* priority/)).not.toBeInTheDocument()
    expect(screen.queryByRole("columnheader", { name: "On" })).toBeNull()
  })

  it("repro #278/#362: an excluded provider stays in the table as a muted unranked row with aligned switch", async () => {
    render(<ProviderOrderSection context={context({
      isOwner: true,
      poolOperations: (provider) => (provider === "brave" ? ["fetch"] : ["search", "fetch"]),
    })} />)
    const table = await screen.findByRole("table", { name: "Search provider order" })
    const firstActive = within(table).getByText("Tavily").closest("tr")
    const lastActive = within(table).getByText("Exa").closest("tr")
    const excluded = within(table).getByText("Brave Search").closest("tr")
    if (!firstActive || !lastActive || !excluded) throw new Error("Missing provider rows")
    // It lives in the table body, so its cells line up with every other row.
    expect(excluded.closest("table")).toBe(table)
    const cells = within(excluded).getAllByRole("cell")
    expect(cells).toHaveLength(within(firstActive).getAllByRole("cell").length)
    // Active rows are not marked disabled; the last active row carries the divider above muted rows.
    expect(firstActive).not.toHaveAttribute("data-disabled")
    expect(firstActive.className).not.toContain("border-b-[var(--border-subtle)]")
    expect(lastActive).not.toHaveAttribute("data-disabled")
    expect(lastActive.className).toContain("border-b-[var(--border-subtle)]")
    expect(excluded).toHaveAttribute("data-disabled", "true")
    expect(excluded.className).not.toContain("border-b-[var(--border-subtle)]")
    expect(within(excluded).getByText("Brave Search").parentElement).toHaveClass("text-[var(--muted)]")
    expect(cells[2]).toHaveClass("text-[var(--muted)]")
    expect(cells[4]).toHaveClass("text-[var(--muted)]")
    // No rank or reorder controls, while the On switch stays aligned in the On column.
    expect(within(excluded).getByLabelText("Not in dispatch order")).toHaveTextContent("—")
    expect(within(excluded).queryByLabelText(/Drag .* priority/)).toBeNull()
    expect(within(excluded).queryByRole("button", { name: /priority/ })).toBeNull()
    expect(within(cells[5]!).getByRole("switch", { name: "Use Brave Search for Search" })).not.toBeChecked()
    // The old loose block is gone.
    expect(screen.queryByText("Not in this order:")).not.toBeInTheDocument()
    expect(screen.queryByText(/Not in this list/)).not.toBeInTheDocument()
  })

  it("shows empty state copy for the owner and other users", async () => {
    const empty = document()
    empty.search.providers = []
    mocks.get.mockResolvedValue(empty)
    const { rerender } = render(<ProviderOrderSection context={context({ ownerContact: "owner@example.com" })} />)
    expect(await screen.findByText(/Ask owner@example.com/)).toBeInTheDocument()
    rerender(<ProviderOrderSection context={context({ isOwner: true })} />)
    expect(screen.getByText("No provider serves Search yet")).toBeInTheDocument()
    expect(screen.getByText(/Set up a provider below and turn on Search/)).toBeInTheDocument()
    expect(screen.queryByRole("link", { name: "Change pools" })).toBeNull()
  })

  it("shows the empty state, not a second warning, when the project has no providers", async () => {
    const empty = document()
    empty.search.providers = []
    empty.search.notAllowed = []
    empty.fetch.providers = []
    mocks.get.mockResolvedValue(empty)
    render(<ProviderOrderSection context={context()} />)
    await waitFor(() => expect(mocks.get).toHaveBeenCalled())
    expect(await screen.findByText("No provider serves Search yet")).toBeInTheDocument()
    expect(screen.queryByText("No provider can serve Search in this project")).toBeNull()
  })

  it("does not point the owner below when nothing is listed below", async () => {
    const empty = document()
    empty.search.providers = []
    empty.search.notAllowed = []
    mocks.get.mockResolvedValue(empty)
    render(<ProviderOrderSection context={context({ isOwner: true })} />)
    expect(await screen.findByText(/Set up a provider and turn on Search/)).toBeInTheDocument()
    expect(screen.queryByText(/below/)).toBeNull()
  })

  it("explains a system-disabled keyless provider and offers an admin link", async () => {
    const order = document()
    order.search.providers = [{ provider: "tavily", name: "Tavily", callCostUsd: 0, keyless: true }]
    mocks.get.mockResolvedValue(order)
    const provider = { providerType: "tavily", name: "Tavily", keyless: true, capability: ["search", "fetch"],
      killSwitch: false, systemEnabledOperations: ["fetch"], available: true, enabled: false,
      credentials: [], bindings: [], effectiveOperations: [] } as ProviderOrderContext["providers"][number]
    const addCapacity = vi.fn()
    const { rerender } = render(<ProviderOrderSection context={context({ providers: [provider], isOwner: true, canEditSystem: true, addCapacity, poolOperations: () => undefined })} />)
    expect(await screen.findByText("No provider can serve Search in this project")).toBeInTheDocument()
    expect(screen.getByRole("link", { name: "Turn on in System Providers" })).toHaveAttribute("href", "/system/providers")
    await userEvent.click(screen.getByRole("button", { name: "Add capacity" }))
    expect(addCapacity).toHaveBeenCalledOnce()
    rerender(<ProviderOrderSection context={context({ providers: [provider], canEditSystem: false, poolOperations: () => undefined })} />)
    expect(screen.queryByRole("link", { name: "Turn on in System Providers" })).toBeNull()
    expect(screen.getByText(/Off in system/)).toBeInTheDocument()
  })

  it("does not warn when an effective provider can serve the operation", async () => {
    const provider = { providerType: "tavily", name: "Tavily", keyless: false, capability: ["search", "fetch"],
      killSwitch: false, systemEnabledOperations: ["search", "fetch"], available: true, enabled: true,
      credentials: [], bindings: [], effectiveOperations: ["search"] } as ProviderOrderContext["providers"][number]
    render(<ProviderOrderSection context={context({ providers: [provider] })} />)
    await screen.findByRole("table", { name: "Search provider order" })
    expect(screen.queryByText("No provider can serve Search in this project")).toBeNull()
    await userEvent.click(screen.getByRole("tab", { name: "Fetch 1" }))
    expect(screen.getByText("No provider can serve Fetch in this project")).toBeInTheDocument()
  })

  it("places off providers below serving providers without a rank or drag control", async () => {
    const makeProvider = (providerType: string, enabled: boolean) => ({
      providerType, name: providerType, keyless: false, capability: ["search"],
      killSwitch: false, systemEnabledOperations: ["search"], available: true, enabled,
      credentials: [], bindings: [], effectiveOperations: enabled ? ["search"] : [],
    } as ProviderOrderContext["providers"][number])
    render(<ProviderOrderSection context={context({ providers: [makeProvider("tavily", false), makeProvider("exa", true)] })} />)
    const table = await screen.findByRole("table", { name: "Search provider order" })
    const rows = within(table).getAllByRole("row")
    expect(rows[1]).toHaveTextContent("Exa")
    expect(rows[2]).toHaveTextContent("Tavily")
    expect(within(rows[2] as HTMLElement).getByLabelText("Not in dispatch order")).toBeInTheDocument()
    expect(within(rows[2] as HTMLElement).queryByLabelText(/Drag/)).toBeNull()
  })

  it("shows the catalog price instead of the order price for a keyless provider without a pool", async () => {
    const order = document()
    order.search.providers[0] = { provider: "tavily", name: "Tavily", callCostUsd: "99", keyless: true }
    mocks.get.mockResolvedValue(order)
    render(<ProviderOrderSection context={context({ isOwner: true, poolOperations: () => undefined })} />)
    const table = await screen.findByRole("table", { name: "Search provider order" })
    // No pool means no operation switch and no "Always on" claim: the row is Off.
    expect(within(table).queryByRole("switch", { name: "Use Tavily for Search" })).toBeNull()
    expect(within(table).queryByText("Always on")).toBeNull()
    const row = within(table).getByText("Tavily").closest("tr")
    if (!row) throw new Error("Missing Tavily row")
    expect(within(row).getByText("Off")).toBeInTheDocument()
    expect(within(row).getByText("Free")).toBeInTheDocument()
    expect(within(table).queryByText(/99/)).toBeNull()
  })

  it("explains system-disabled not_allowed rows without misleadingly prompting to turn them on here", async () => {
    const order = document()
    order.search.providers = [{ provider: "scrapecreators", name: "ScrapeCreators", callCostUsd: "0.00188", keyless: false }]
    order.search.notAllowed = ["exa"]
    mocks.get.mockResolvedValue(order)
    const sc = { providerType: "scrapecreators", name: "ScrapeCreators", keyless: false, capability: ["search", "fetch"],
      killSwitch: true, systemEnabledOperations: [], available: true, enabled: false,
      credentials: [], bindings: [], effectiveOperations: [] } as ProviderOrderContext["providers"][number]
    const exa = { providerType: "exa", name: "Exa", keyless: false, capability: ["search", "fetch"],
      killSwitch: true, systemEnabledOperations: [], available: true, enabled: false,
      credentials: [], bindings: [], effectiveOperations: [] } as ProviderOrderContext["providers"][number]
    render(<ProviderOrderSection context={context({ providers: [sc, exa], isOwner: true, canEditSystem: true, poolOperations: () => ["fetch"] })} />)
    const table = await screen.findByRole("table", { name: "Search provider order" })
    const scRow = within(table).getByText("ScrapeCreators").closest("tr") as HTMLElement
    expect(within(scRow).getByText("Disabled by system")).toBeInTheDocument()
    expect(within(scRow).getByText("ScrapeCreators").parentElement).toHaveClass("whitespace-nowrap")
    const exaRow = within(table).getByText("Exa").closest("tr") as HTMLElement
    expect(exaRow).toHaveTextContent(/Not in the Search order\. Off in system\./)
    expect(exaRow).not.toHaveTextContent(/Turn it on to add it to the end/)
    expect(within(exaRow).getByRole("link", { name: "Turn on in System Providers" })).toHaveAttribute("href", "/system/providers")
  })

})
