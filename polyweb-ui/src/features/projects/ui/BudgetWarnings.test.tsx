import { afterEach, describe, expect, it, vi } from "vitest"
import { act, render, screen } from "@testing-library/react"
import { MemoryRouter } from "react-router"
import type { ProjectPool } from "@/domains/projects"
import { deferred } from "@/test/fetchMock"
import { BudgetWarnings } from "./BudgetWarnings"

const api = vi.hoisted(() => ({ listProjectPools: vi.fn() }))
vi.mock("@/domains/projects", async (importOriginal) => ({ ...await importOriginal<typeof import("@/domains/projects")>(), ...api }))

const pool = (id: string, used: number, limit: number): ProjectPool => ({
  pool_id: id, label: id, provider_type: "tavily", key_label: "k", owner: { user_id: "u" },
  rate: { limit: null, window_seconds: 60 }, budget: { limit, period: "month" },
  budget_used: used, operations: ["search"],
})

describe("BudgetWarnings", () => {
  afterEach(() => vi.clearAllMocks())

  it("warns about a key near its budget and links to the project's providers", async () => {
    api.listProjectPools.mockResolvedValue([pool("a", 9, 10)])
    render(<MemoryRouter><BudgetWarnings accountId="acc" projectId="p1" enabled /></MemoryRouter>)
    const section = await screen.findByRole("region", { name: "Budget warnings" })
    expect(section).toHaveTextContent("Tavily has used 90% of its $10.00 monthly budget")
    expect(screen.getByRole("link", { name: "Review limits" })).toHaveAttribute("href", "/p/p1/providers")
  })

  it("shows nothing below 80% and loads nothing without permission", async () => {
    const pools = deferred<ProjectPool[]>()
    api.listProjectPools.mockReturnValue(pools.promise)
    const { unmount } = render(<MemoryRouter><BudgetWarnings accountId="acc" projectId="p1" enabled /></MemoryRouter>)
    // Settle the load inside act, so the ready state has rendered before the absence check.
    await act(async () => pools.resolve([pool("a", 1, 10)]))
    expect(screen.queryByRole("region", { name: "Budget warnings" })).toBeNull()
    unmount()
    api.listProjectPools.mockClear()
    render(<MemoryRouter><BudgetWarnings accountId="acc" projectId="p1" enabled={false} /></MemoryRouter>)
    expect(api.listProjectPools).not.toHaveBeenCalled()
  })

  it("marks a reached budget, including a $0.00 cap, as danger", async () => {
    api.listProjectPools.mockResolvedValue([pool("zero", 0, 0)])
    render(<MemoryRouter><BudgetWarnings accountId="acc" projectId="p1" enabled /></MemoryRouter>)
    const section = await screen.findByRole("region", { name: "Budget warnings" })
    expect(section).toHaveTextContent("Tavily has reached its $0.00 monthly budget")
    expect(section.className).toContain("--status-danger")
  })
})
