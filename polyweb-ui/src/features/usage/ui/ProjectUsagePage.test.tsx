import { afterEach, describe, expect, it, vi } from "vitest"
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { MemoryRouter } from "react-router"
import { ProjectScopeContext, ProjectsContext } from "@/domains/projects/state/context"
import { deferred, err, installFetchStub, ok, type RecordedRequest } from "@/test/fetchMock"
import {
  PROJECT_ADMIN_PERMISSIONS,
  PROJECT_ALPHA_ID,
  PROJECT_BETA_ID,
  PROJECT_MEMBER_PERMISSIONS,
  projectScopeValue,
  projectsContextFixture,
} from "@/test/accessFixtures"
import { ProjectUsagePage } from "./ProjectUsagePage"

const USAGE_PATH = `/api/v1/projects/${PROJECT_ALPHA_ID}/usage`
const METRICS_PATH = `/api/v1/projects/${PROJECT_ALPHA_ID}/cache/metrics`
const ENTRIES_PATH = `/api/v1/projects/${PROJECT_ALPHA_ID}/cache/entries`

function usagePayload(projectId: string, provider = "tavily") {
  return {
    project_id: projectId,
    totals: [
      { provider, operation: "search", total_units: "12", event_count: 4, unit_kind: "CREDIT" },
    ],
    recent_usage: [
      {
        provider,
        operation: "search",
        units: "3",
        observed_at: "2026-10-30T10:00:00Z",
        latency_ms: 210,
        status: "success",
        unit_kind: "CREDIT",
      },
    ],
    generated_at: "2026-10-30T10:00:01Z",
  }
}

/** A windowed payload: three providers, two daily buckets, and the cost partly estimated. */
function dashboardPayload() {
  const figures = (calls: number, cost: string, credits: string) => ({ calls, cost_usd: cost, provider_credits: credits })
  return {
    project_id: PROJECT_ALPHA_ID, generated_at: "2026-12-13T11:00:00Z", window: "30d",
    totals: [
      { provider: "exa", operation: "search", total_units: "0.035", event_count: 6, unit_kind: "USD" },
      { provider: "brave", operation: "search", total_units: "9", event_count: 9, unit_kind: "REQUEST", cost_usd: "0.045", cost_estimated: true, unpriced_event_count: 0 },
      { provider: "tavily", operation: "search", total_units: "12", event_count: 4, unit_kind: "CREDIT" },
    ],
    recent_usage: [],
    summary: { total_calls: 19, total_cost_usd: "0.08", total_provider_credits: "12", providers_count: 3, cost_estimated: true, unpriced_calls: 4 },
    by_provider: [
      { provider: "exa", ...figures(6, "0.035", "0") },
      { provider: "brave", ...figures(9, "0.045", "0") },
      { provider: "tavily", ...figures(4, "0", "12") },
    ],
    by_operation: [{ operation: "search", ...figures(19, "0.08", "12") }],
    daily_buckets: [
      { date: "2026-12-12", bucket_start: "2026-12-12T00:00:00Z", ...figures(15, "0.06", "8") },
      { date: "2026-12-13", bucket_start: "2026-12-13T00:00:00Z", ...figures(4, "0.02", "4") },
    ],
  }
}

function metricsPayload(overrides: Record<string, unknown> = {}) {
  return {
    window: "30d", window_hours: 720, total_lookups: 20, total_hits: 15, total_misses: 5, total_bypasses: 0, hit_rate: 0.75,
    hits_by_tier: { exact: 10, hybrid: 5 }, estimated_savings_usd: "0.05", quota_calls_avoided: 15,
    avg_hit_latency_ms: 12, avg_miss_latency_ms: 210, speedup_factor: 17.5,
    storage_entries: 4, storage_bytes: 2048, max_cache_bytes: 536_870_912, head_hit_share: 0.68, one_hit_tail_ratio: 0.24,
    categories: [{ category: "semi_static", entries: 4, pinned_entries: 0, payload_bytes: 2048, hits: 15, misses: 5, hit_rate: 0.75, avg_ttl_seconds: 3600 }],
    timeline: [{ bucket_start: "2026-12-13T00:00:00Z", exact_hits: 12, semantic_hits: 0, bm25_hits: 0, hybrid_hits: 0, url_hits: 0, misses: 3, savings_usd: "0.04" }],
    active_backend: "sqlite", active_retrieval_mode: "hybrid", active_scope: "project", generated_at: "2026-12-13T11:00:00Z",
    ...overrides,
  }
}

function stubDashboard(
  metrics: (req: RecordedRequest) => Response = () => ok(metricsPayload()),
  usage: () => Response = () => ok(dashboardPayload()),
) {
  return installFetchStub((req) => {
    if (req.url.includes("/cache/metrics")) return metrics(req)
    if (req.url.includes("/cache/entries")) return ok({ items: [], total: 0 })
    if (req.url.startsWith(USAGE_PATH)) return usage()
    return err(404, null)
  })
}

function page(projectId: string, { entry = `/p/${projectId}/usage`, permissions = PROJECT_ADMIN_PERMISSIONS }: { entry?: string; permissions?: readonly string[] } = {}) {
  return (
    <MemoryRouter initialEntries={[entry]}>
      <ProjectsContext.Provider value={projectsContextFixture()}>
        <ProjectScopeContext.Provider value={projectScopeValue(projectId, permissions)}>
          <ProjectUsagePage />
        </ProjectScopeContext.Provider>
      </ProjectsContext.Provider>
    </MemoryRouter>
  )
}

/** One KPI tile of the Totals strip by its label. */
const stat = (label: string): HTMLElement => screen.getByText(label, { selector: "dt" }).parentElement as HTMLElement
const headline = (): HTMLElement => screen.getByRole("list", { name: "Usage by provider" }).previousElementSibling as HTMLElement
const urls = (stub: { requests: RecordedRequest[] }, path: string): string[] => stub.requests.map((req) => req.url).filter((url) => url.startsWith(path))
/** First-cell text of each body row of one table, in rendered order. */
const firstCells = (table: HTMLElement): string[] => [...table.querySelectorAll("tbody tr")].map((row) => row.querySelector("td")?.textContent ?? "")
/** Share bar of one ranked provider of the hero. */
const shareBar = (item: HTMLElement): HTMLElement | null => item.querySelector("div[aria-hidden='true'] > span")

describe("ProjectUsagePage", () => {
  afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals() })

  it("reads usage and cache metrics on one 30-day window and shows the headline, ranked providers, totals and mix", async () => {
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {})
    const stub = stubDashboard()
    render(page(PROJECT_ALPHA_ID))

    expect(screen.getByRole("heading", { name: "Usage" })).toBeInTheDocument()
    expect(screen.getByText("What this project's calls cost, and what the cache answered instead")).toBeInTheDocument()
    const providers = await screen.findByRole("list", { name: "Usage by provider" })
    expect(headline()).toHaveTextContent("Estimated ~$0.0819 live calls, 3 providers, partly estimated from catalog prices, 4 calls without a known price")
    const ranked = within(providers).getAllByRole("listitem")
    expect(ranked[0]).toHaveTextContent(/Brave Search\s*9 calls\s*\$0\.045/)
    expect(ranked[1]).toHaveTextContent(/Exa\s*6 calls\s*\$0\.035/)
    expect(ranked[2]).toHaveTextContent(/Tavily\s*4 calls\s*\$0\.00\s*0\.0% of cost/)
    expect(shareBar(ranked[0]!)).toHaveStyle({ width: "56.25%" })
    // A 0.0% share draws no bar, not a 1% stub.
    expect(shareBar(ranked[2]!)).toHaveStyle({ width: "0%" })
    expect(screen.getByText("Dec 12", { selector: "span" }).parentElement).toHaveClass("justify-between")
    expect(urls(stub, USAGE_PATH)).toEqual([`${USAGE_PATH}?window=30d`])
    expect(urls(stub, METRICS_PATH)).toEqual([`${METRICS_PATH}?window=30d`])
    expect(screen.getByRole("button", { name: "30d" })).toHaveAttribute("aria-pressed", "true")
    expect(screen.getByRole("button", { name: "Cost" })).toHaveAttribute("aria-pressed", "true")

    expect(await screen.findByText("75.0% hit rate")).toBeInTheDocument()
    expect(stat("Processed calls")).toHaveTextContent("3415 cached, 19 live")
    expect(stat("Cache hits")).toHaveTextContent("1575.0% hit rate")
    expect(stat("Live upstream calls")).toHaveTextContent("19Estimated ~$0.08 spent")
    expect(stat("Estimated cache savings")).toHaveTextContent("Estimated ~$0.0515 upstream calls avoided · estimate, not invoice reduction")
    expect(within(stat("Estimated cache savings")).getByText("$0.05").parentElement).toHaveClass("text-[var(--accent-seafoam)]")
    expect(stat("Cache speed")).toHaveTextContent("17.5x faster12 ms hit vs 210 ms live")
    expect(within(screen.getByRole("list", { name: "Spend" })).getAllByRole("listitem").map((item) => item.textContent)).toEqual([
      "Paid upstream$0.0862%", "Est. avoided by cache$0.0538%",
    ])
    expect(within(screen.getByRole("list", { name: "Traffic" })).getAllByRole("listitem").map((item) => item.textContent)).toEqual([
      "Exact cache (L1)1029%", "Semantic cache (L2)515%", "Live upstream1956%",
    ])
    expect(screen.getByRole("list", { name: "Retrieval tier breakdown" })).toBeInTheDocument()

    const totals = screen.getByRole("table", { name: "Usage totals" })
    expect(within(totals).getAllByRole("columnheader").map((cell) => cell.textContent)).toEqual([
      "Provider", "Operation", "Share", "Calls", "Cost", "Provider credits",
    ])
    expect(within(totals).getByText("Brave Search").closest("tr")).toHaveTextContent("56.3%")
    const link = screen.getByRole("link", { name: "See every call in Activity" })
    expect(link).toHaveAttribute("href", `/p/${PROJECT_ALPHA_ID}/activity`)
    expect(link.closest("section[aria-labelledby]")).toBeNull()
    expect(screen.queryByRole("tab")).toBeNull()
    expect(consoleError).not.toHaveBeenCalled()
  })

  it("switches the metric, the shared window, and the provider filter, and refreshes both reads", async () => {
    const user = userEvent.setup()
    const stub = stubDashboard()
    render(page(PROJECT_ALPHA_ID))
    await screen.findByRole("list", { name: "Usage by provider" })

    await user.click(screen.getByRole("button", { name: "Calls" }))
    expect(headline()).toHaveTextContent(/^1919 live calls, 3 providers, \$0\.08 spent$/)
    expect(screen.getByRole("heading", { name: "Daily calls" })).toBeInTheDocument()
    const column = screen.getByRole("button", { name: "Dec 13: 4 live, 12 cached (75.0% cached)" })
    fireEvent.focus(column)
    expect(screen.getByText("Dec 13: 4 live, 12 cached (75.0% cached)")).toBeInTheDocument()
    await user.click(column)
    expect(column).toHaveAttribute("aria-pressed", "true")
    await user.click(screen.getByRole("button", { name: "Credits" }))
    expect(screen.getByRole("heading", { name: "Daily credits" })).toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Dec 13: 4 credits" })).toHaveAttribute("aria-pressed", "false")
    await user.click(screen.getByRole("button", { name: "7d" }))
    await screen.findByRole("list", { name: "Usage by provider" })
    await user.click(screen.getByRole("combobox", { name: "Provider filter" }))
    await user.click(screen.getByRole("option", { name: "Exa" }))
    expect(await screen.findByText("Cache figures cover every provider, so they are left out while one provider is selected")).toBeInTheDocument()
    await screen.findByRole("list", { name: "Usage by provider" })
    expect(stat("Cache hits")).toHaveTextContent("—No cache figures for this view")
    const entriesBefore = urls(stub, ENTRIES_PATH).length
    await user.click(screen.getByRole("button", { name: "Refresh" }))

    await waitFor(() => expect(urls(stub, USAGE_PATH)).toEqual([
      `${USAGE_PATH}?window=30d`, `${USAGE_PATH}?window=7d`, `${USAGE_PATH}?window=7d&provider=exa`, `${USAGE_PATH}?window=7d&provider=exa`,
    ]))
    expect(urls(stub, METRICS_PATH)).toEqual([`${METRICS_PATH}?window=30d`, `${METRICS_PATH}?window=7d`, `${METRICS_PATH}?window=7d`])
    expect(urls(stub, ENTRIES_PATH)).toHaveLength(entriesBefore + 1)
  })

  it("shows <1 ms in Cache speed captions and separates unpriced, mixed, and free cache savings", async () => {
    const user = userEvent.setup()
    stubDashboard(() => ok(metricsPayload({ avg_hit_latency_ms: 0.58, avg_miss_latency_ms: 37.2, speedup_factor: 64.1 })))
    const { unmount } = render(page(PROJECT_ALPHA_ID))

    await waitFor(() => expect(stat("Cache speed")).toHaveTextContent("64.1x faster"))
    expect(stat("Cache speed")).toHaveTextContent("<1 ms hit vs 37 ms live")
    unmount()

    // All-unpriced window: KPI, Spend mix bar, Timeline readout, Day rollup, and zero-credit Credits empty state.
    stubDashboard(
      () => ok(metricsPayload({
        total_hits: 3, quota_calls_avoided: 3, estimated_savings_usd: "0", unpriced_hits: 3,
        timeline: [{ bucket_start: "2026-12-13T00:00:00Z", exact_hits: 3, semantic_hits: 0, bm25_hits: 0, hybrid_hits: 0, url_hits: 0, misses: 1, bypasses: 0, hit_rate: 0.75, savings_usd: "0", unpriced_hits: 3 }],
      })),
      () => ok({
        ...dashboardPayload(),
        daily_buckets: [{ date: "2026-12-13", bucket_start: "2026-12-13T00:00:00Z", calls: 4, cost_usd: "0.02", provider_credits: "0" }],
      }),
    )
    const rAll = render(page(PROJECT_ALPHA_ID))
    await waitFor(() => expect(stat("Estimated cache savings")).toHaveTextContent("—Pricing unavailable · 3 upstream calls avoided"))
    expect(within(screen.getByRole("list", { name: "Spend" })).getAllByRole("listitem").map((i) => i.textContent)).toEqual([
      "Paid upstream$0.08", "Est. avoided by cache—Pricing unavailable",
    ])
    expect(screen.getByRole("button", { name: "Dec 13: $0.02 spent, pricing unavailable (3 unpriced hits)" })).toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Credits" }))
    expect(screen.getByText("No activity in this window")).toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Cost" }))
    await user.click(screen.getByRole("button", { name: "Day" }))
    const dec13 = within(screen.getByRole("table", { name: "Usage breakdown" })).getByText("Dec 13").closest("tr")!
    expect(within(dec13).getByTitle("Pricing unavailable for 3 cache hits")).toHaveTextContent("—")
    rAll.unmount()

    // Mixed priced+unpriced, mixed $0+unpriced, and $0-avoided hit days.
    stubDashboard(() => ok(metricsPayload({
      total_hits: 7, quota_calls_avoided: 7, estimated_savings_usd: "0.04", unpriced_hits: 2,
      timeline: [
        { bucket_start: "2026-12-11T00:00:00Z", exact_hits: 2, semantic_hits: 0, bm25_hits: 0, hybrid_hits: 0, url_hits: 0, misses: 0, bypasses: 0, hit_rate: 1, savings_usd: "0", unpriced_hits: 1 },
        { bucket_start: "2026-12-12T00:00:00Z", exact_hits: 2, semantic_hits: 0, bm25_hits: 0, hybrid_hits: 0, url_hits: 0, misses: 0, bypasses: 0, hit_rate: 1, savings_usd: "0", unpriced_hits: 0 },
        { bucket_start: "2026-12-13T00:00:00Z", exact_hits: 3, semantic_hits: 0, bm25_hits: 0, hybrid_hits: 0, url_hits: 0, misses: 1, bypasses: 0, hit_rate: 0.75, savings_usd: "0.04", unpriced_hits: 1 },
      ],
    })))
    render(page(PROJECT_ALPHA_ID))
    await waitFor(() => expect(stat("Estimated cache savings")).toHaveTextContent("2 unpriced"))
    expect(screen.getByRole("button", { name: "Dec 13: $0.02 spent, $0.04 est. avoided by cache (1 unpriced)" })).toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Day" }))
    const table = screen.getByRole("table", { name: "Usage breakdown" })
    expect(within(within(table).getByText("Dec 13").closest("tr")!).getByTitle(/1 unpriced hit excluded/)).toHaveTextContent("Estimated ~$0.04")
    const dec12Cell = within(within(table).getByText("Dec 12").closest("tr")!).getByTitle("No estimated spend avoided ($0.00)")
    expect(dec12Cell).toHaveTextContent("$0.00")
    const dec11Cell = within(within(table).getByText("Dec 11").closest("tr")!).getByTitle(/1 unpriced hit excluded/)
    expect(dec11Cell).toHaveTextContent("$0.00")
    expect(dec11Cell.getAttribute("title")).toBe("No estimated spend avoided ($0.00) (1 unpriced hit excluded)")
    expect(dec11Cell.getAttribute("title")).not.toMatch(/Genuinely free/i)
    expect(dec12Cell.getAttribute("title")).not.toMatch(/Genuinely free/i)
  })

  it("breaks the window down by provider, operation, or day with cache columns per day", async () => {
    const user = userEvent.setup()
    stubDashboard()
    render(page(PROJECT_ALPHA_ID))
    await screen.findByRole("table", { name: "Usage totals" })
    await screen.findByText("75.0% hit rate")

    await user.click(screen.getByRole("button", { name: "Operation" }))
    const operations = screen.getByRole("table", { name: "Usage breakdown" })
    expect(within(operations).getAllByRole("columnheader").map((cell) => cell.textContent)).toEqual([
      "Operation", "Share", "Calls", "Cost", "Provider credits",
    ])
    expect(within(operations).getByText("Search").closest("tr")).toHaveTextContent("Search100.0%19Estimated ~$0.0812")

    await user.click(screen.getByRole("button", { name: "Day" }))
    const days = screen.getByRole("table", { name: "Usage breakdown" })
    expect(within(days).getAllByRole("columnheader").map((cell) => cell.textContent)).toEqual([
      "Day", "Share", "Calls", "Cache hits", "Cost", "Est. avoided", "Provider credits",
    ])
    expect(within(days).getAllByRole("row").slice(1).map((row) => row.textContent)).toEqual([
      "Dec 1325.0%41280%$0.02Estimated ~$0.044", "Dec 1275.0%150$0.06—8",
    ])
    expect(screen.queryByRole("table", { name: "Usage totals" })).toBeNull()

    await user.click(within(screen.getByRole("group", { name: "Usage time window" })).getByRole("button", { name: "24h" }))
    await screen.findByRole("table", { name: "Usage totals" })
    const hourBtn = within(screen.getByRole("group", { name: "Breakdown view" })).getByRole("button", { name: "Hour" })
    await user.click(hourBtn)
    expect(hourBtn).toHaveAttribute("aria-pressed", "true")
    expect(within(screen.getByRole("table", { name: "Usage breakdown" })).getAllByRole("columnheader")[0]).toHaveTextContent("Hour")

    await user.click(within(screen.getByRole("group", { name: "Breakdown view" })).getByRole("button", { name: "Provider" }))
    await user.click(within(screen.getByRole("group", { name: "Usage metric" })).getByRole("button", { name: "Credits" }))
    const totals = screen.getByRole("table", { name: "Usage totals" })
    expect(within(totals).getAllByRole("row")[1]).toHaveTextContent(/Tavily.*100\.0%/)
  })

  it("shows free for zero-priced calls and not reported for unknown prices", async () => {
    const user = userEvent.setup()
    const operation = {
      strategy: "lowest_cost", has_saved_custom: false, not_allowed: [],
      providers: [
        { provider: "keenable", name: "Keenable", call_cost_usd: 0, keyless: true },
        { provider: "tavily", name: "Tavily", call_cost_usd: null, keyless: false },
      ],
    }
    installFetchStub((req) => {
      if (req.url.endsWith("/routing/order")) return ok({ revision: 1, search: operation, fetch: operation })
      return ok({
        project_id: PROJECT_ALPHA_ID,
        totals: [
          { provider: "keenable", operation: "search", total_units: 1, event_count: 1, unit_kind: "REQUEST" },
          { provider: "tavily", operation: "search", total_units: 2, event_count: 2, unit_kind: "CREDIT" },
          { provider: "tavily", operation: "fetch", total_units: 0, event_count: 1, unit_kind: "CREDIT", cost_usd: "0", unpriced_event_count: 0 },
        ],
        by_operation: [
          { operation: "search", calls: 3, cost_usd: "0", provider_credits: "2" },
          { operation: "fetch", calls: 1, cost_usd: "0", provider_credits: "0" },
        ],
        recent_usage: [], generated_at: "x",
      })
    })
    render(page(PROJECT_ALPHA_ID))
    const totals = await screen.findByRole("table", { name: "Usage totals" })
    expect((await within(totals).findAllByText("Free")).length).toBeGreaterThanOrEqual(2)
    const tavily = within(totals).getAllByText("Tavily")[0]!.closest("tr")!
    expect(within(tavily).getAllByText("—").length).toBeGreaterThan(0)
    await user.click(screen.getByRole("button", { name: "Operation" }))
    const opTable = screen.getByRole("table", { name: "Usage breakdown" })
    const fetchRow = within(opTable).getByText("Fetch").closest("tr")!
    expect(within(fetchRow).getByText("Free")).toBeInTheDocument()
    expect(within(fetchRow).getByText("0")).toBeInTheDocument()
    // The routing order lists the project's providers in the filter even before any call.
    await user.click(screen.getByRole("combobox", { name: "Provider filter" }))
    expect(screen.getAllByRole("option").map((option) => option.textContent)).toEqual(["All providers", "Keenable", "Tavily"])
  })

  it("adds a total row that sums each unit column on its own", async () => {
    installFetchStub(() =>
      ok({
        project_id: PROJECT_ALPHA_ID,
        totals: [
          { provider: "exa", operation: "search", total_units: "0.035", event_count: 6, unit_kind: "USD" },
          { provider: "brave", operation: "search", total_units: "9", event_count: 9, unit_kind: "REQUEST" },
        ],
        recent_usage: [],
        generated_at: "x",
      })
    )
    render(page(PROJECT_ALPHA_ID))

    const totals = await screen.findByRole("table", { name: "Usage totals" })
    expect(within(totals).getAllByRole("columnheader").map((cell) => cell.textContent)).toEqual([
      "Provider", "Operation", "Share", "Calls", "Cost",
    ])
    const totalRow = within(totals).getByText("Total").closest("tr")!
    expect(within(totalRow).queryByText("Known cost")).not.toBeInTheDocument()
    const brave = within(totals).getByText("Brave Search").closest("tr")!
    expect(within(brave).getAllByText("—").some((cell) => cell.className.includes("text-[var(--muted)]"))).toBe(true)
    expect(within(totalRow).getByText("15")).toBeInTheDocument()
    expect(within(totalRow).getByText("$0.035")).toBeInTheDocument()
  })

  it("shows estimated costs beside a legacy server's reported dollars", async () => {
    installFetchStub(() =>
      ok({
        project_id: PROJECT_ALPHA_ID,
        totals: [
          { provider: "exa", operation: "search", total_units: "0.035", event_count: 6, unit_kind: "USD" },
          {
            provider: "brave", operation: "search", total_units: "9", event_count: 9, unit_kind: "REQUEST",
            cost_usd: "0.045", cost_estimated: true, unpriced_event_count: 0,
          },
        ],
        recent_usage: [],
        generated_at: "x",
      })
    )
    render(page(PROJECT_ALPHA_ID))

    const totals = await screen.findByRole("table", { name: "Usage totals" })
    expect(within(totals).getByRole("columnheader", { name: "Cost" })).toHaveAttribute(
      "title",
      "Provider charges in US dollars. ~ marks an estimate from the catalog price; totals include known costs only"
    )
    const exa = within(totals).getByText("Exa").closest("tr")!
    expect(within(exa).getByText("$0.035")).not.toHaveAttribute("title")
    const brave = within(totals).getByText("Brave Search").closest("tr")!
    const braveCost = within(brave).getByRole("cell", { name: "Estimated $0.045" })
    expect(braveCost).toHaveAttribute("title", "Estimated from the catalog price")
    expect(braveCost).toHaveTextContent("~$0.045")
    expect(within(braveCost).getByText("~")).toHaveAttribute("aria-hidden", "true")
    expect(within(braveCost).getByText("Estimated")).toHaveClass("sr-only")
    const totalRow = within(totals).getByText("Total").closest("tr")!
    expect(within(totalRow).getByRole("cell", { name: "Estimated $0.08" })).toHaveTextContent("~$0.08")
  })

  it("shows the empty states of a window without calls and zero-lookup cache KPIs", async () => {
    stubDashboard(
      () => ok(metricsPayload({
        total_lookups: 0, total_hits: 0, total_misses: 0, hit_rate: 0, hits_by_tier: {},
        estimated_savings_usd: "0", quota_calls_avoided: 0, avg_hit_latency_ms: 0, avg_miss_latency_ms: 0,
        speedup_factor: null, categories: [], timeline: [],
      })),
      () => ok({ project_id: PROJECT_ALPHA_ID, totals: [], recent_usage: [], generated_at: "x" }),
    )
    render(page(PROJECT_ALPHA_ID))

    expect(await screen.findAllByText("No usage recorded for this project yet")).toHaveLength(1)
    expect(screen.getByText("No provider calls in this window")).toBeInTheDocument()
    expect(screen.getByText("No activity in this window")).toBeInTheDocument()
    expect(await screen.findByText("No lookups in this window")).toBeInTheDocument()
    expect(stat("Cache speed")).toHaveTextContent("Waiting for cache hits")
  })

  it("aborts the old project's read on a switch and ignores its late result", async () => {
    const alpha = deferred<Response>()
    const stub = installFetchStub((req) => {
      if (req.url.startsWith(USAGE_PATH)) return alpha.promise
      return req.url.includes(PROJECT_ALPHA_ID) ? err(404, null) : ok(usagePayload(PROJECT_BETA_ID, "exa"))
    })
    const view = render(page(PROJECT_ALPHA_ID))
    view.rerender(page(PROJECT_BETA_ID))

    expect(stub.requests.find((req) => req.url.startsWith(USAGE_PATH))?.signal?.aborted).toBe(true)
    const totals = await screen.findByRole("table", { name: "Usage totals" })
    expect(within(totals).getByText("Exa")).toBeInTheDocument()

    alpha.resolve(ok(usagePayload(PROJECT_ALPHA_ID)))
    await alpha.promise
    expect(within(totals).queryByText("Tavily")).toBeNull()
  })

  it("opens a legacy ?tab=cache deep link as the unified view, scrolled to read-only cache operations", async () => {
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {})
    const scrollIntoView = vi.fn()
    Element.prototype.scrollIntoView = scrollIntoView
    const stub = stubDashboard()
    render(page(PROJECT_ALPHA_ID, { entry: `/p/${PROJECT_ALPHA_ID}/usage?tab=cache&window=90d`, permissions: PROJECT_MEMBER_PERMISSIONS }))

    await screen.findByRole("list", { name: "Usage by provider" })
    await waitFor(() => expect(scrollIntoView).toHaveBeenCalledTimes(1))
    expect(scrollIntoView.mock.contexts[0]).toHaveProperty("id", "usage-cache")
    expect(screen.getByRole("button", { name: "90d" })).toHaveAttribute("aria-pressed", "true")
    expect(urls(stub, USAGE_PATH)).toEqual([`${USAGE_PATH}?window=90d`])
    expect(urls(stub, METRICS_PATH)).toEqual([`${METRICS_PATH}?window=90d`])
    expect(await screen.findByRole("table", { name: "Cache volatility categories" })).toBeInTheDocument()
    expect(await screen.findByText("No cached entries yet")).toBeInTheDocument()
    expect(screen.queryByRole("button", { name: /clear|purge|delete|pin|sweep/i })).toBeNull()
    expect(screen.queryByRole("tab")).toBeNull()
    expect(consoleError).not.toHaveBeenCalled()
    delete (Element.prototype as Partial<Element>).scrollIntoView
  })

  it("keeps usage on screen when cache metrics fail, avoids loading flashes, and skips cache reads without settings.read", async () => {
    const user = userEvent.setup()
    const pendingCache = deferred<Response>()
    let metricCalls = 0
    installFetchStub((req) => {
      if (req.url.includes("/cache/metrics")) {
        metricCalls += 1
        if (metricCalls === 1) return pendingCache.promise
        return ok(metricsPayload({ total_lookups: 5, total_hits: 4, total_misses: 1, hit_rate: 0.8, speedup_factor: 0.5, quota_calls_avoided: 1 }))
      }
      if (req.url.includes("/cache/entries")) return ok({ items: [], total: 0 })
      if (req.url.startsWith(USAGE_PATH)) return ok(dashboardPayload())
      return err(404, null)
    })
    const view = render(page(PROJECT_ALPHA_ID))
    expect(await screen.findByRole("list", { name: "Usage by provider" })).toBeInTheDocument()
    expect(stat("Processed calls")).toHaveTextContent("Loading cache figures…")
    expect(stat("Processed calls")).not.toHaveTextContent("Live calls only")

    pendingCache.resolve(err(503, { detail: "cache offline" }))
    expect(await screen.findByRole("alert")).toHaveTextContent("Cache analytics are unavailable: cache offline")
    expect(stat("Cache speed")).toHaveTextContent("—No cache figures for this view")
    expect(stat("Estimated cache savings")).toHaveTextContent(/^Estimated cache savings—No cache figures for this view$/)
    expect(screen.queryByRole("list", { name: "Spend" })).toBeNull()
    expect(screen.getByRole("button", { name: "Dec 13: $0.02 spent" })).toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Retry" }))
    expect(await screen.findByText("80.0% hit rate")).toBeInTheDocument()
    expect(stat("Cache speed")).toHaveTextContent("12 ms12 ms hit vs 210 ms live")
    expect(stat("Estimated cache savings")).toHaveTextContent("1 upstream call avoided")

    view.unmount()
    const reads = installFetchStub((req) => (req.url.startsWith(`/api/v1/projects/${PROJECT_BETA_ID}/usage`) ? ok({
      ...dashboardPayload(),
      summary: { total_calls: 4, total_cost_usd: "0", total_provider_credits: "12", providers_count: 1, cost_estimated: false, unpriced_calls: 4 },
    }) : err(404, null)))
    render(page(PROJECT_BETA_ID, { entry: `/p/${PROJECT_BETA_ID}/usage?provider=all`, permissions: PROJECT_MEMBER_PERMISSIONS.filter((p) => p !== "settings.read") }))
    expect(await screen.findByText("Cache analytics unavailable")).toBeInTheDocument()
    await screen.findByRole("list", { name: "Usage by provider" })
    expect(urls(reads, `/api/v1/projects/${PROJECT_BETA_ID}/usage`)).toEqual([`/api/v1/projects/${PROJECT_BETA_ID}/usage?window=30d`])
    expect(reads.requests.some((req) => req.url.includes("/cache/"))).toBe(false)
    expect(stat("Cache hits")).toHaveTextContent("—No cache figures for this view")
    expect(stat("Live upstream calls")).toHaveTextContent("12 provider credits")
    expect(stat("Live upstream calls")).not.toHaveTextContent("$0.00 spent")
    expect(stat("Estimated cache savings")).not.toHaveTextContent("$0.00")
    expect(screen.queryByRole("heading", { name: "Spend and traffic" })).toBeNull()
  })

  it("shows no fabricated cache figures while one provider is selected", async () => {
    const user = userEvent.setup()
    stubDashboard()
    render(page(PROJECT_ALPHA_ID, { entry: `/p/${PROJECT_ALPHA_ID}/usage?provider=exa` }))
    await screen.findByRole("list", { name: "Usage by provider" })
    await screen.findByRole("table", { name: "Cache volatility categories" })

    expect(stat("Estimated cache savings")).toHaveTextContent(/^Estimated cache savings—No cache figures for this view$/)
    expect(stat("Processed calls")).toHaveTextContent("19Live calls only")
    expect(screen.queryByRole("heading", { name: "Spend and traffic" })).toBeNull()
    expect(screen.queryByRole("list", { name: "Traffic" })).toBeNull()
    expect(screen.queryByText("Est. avoided by cache")).toBeNull()
    expect(screen.getByRole("button", { name: "Dec 13: $0.02 spent" })).toBeInTheDocument()
    expect(screen.queryByRole("button", { name: /avoided by cache/ })).toBeNull()

    await user.click(screen.getByRole("button", { name: "Calls" }))
    // The chart header holds the title, the readout and the legend.
    const chartHeader = screen.getByRole("heading", { name: "Daily calls" }).parentElement?.parentElement
    expect(chartHeader).toHaveTextContent(/^Daily callsPoint at a column for its figuresLive$/)
    const column = screen.getByRole("button", { name: "Dec 13: 4 live" })
    fireEvent.focus(column)
    expect(screen.getByText("Dec 13: 4 live")).toBeInTheDocument()
    expect(screen.queryByText(/cached\)/)).toBeNull()
  })

  it("ranks the provider and operation breakdowns by the active metric", async () => {
    const user = userEvent.setup()
    const figures = (calls: number, cost: string, credits: string) => ({ calls, cost_usd: cost, provider_credits: credits })
    const payload = {
      ...dashboardPayload(),
      totals: [
        { provider: "tavily", operation: "search", total_units: "12", event_count: 4, unit_kind: "CREDIT" },
        { provider: "brave", operation: "search", total_units: "9", event_count: 9, unit_kind: "REQUEST", cost_usd: "0.045", cost_estimated: true, unpriced_event_count: 0 },
        { provider: "exa", operation: "search", total_units: "0.035", event_count: 12, unit_kind: "USD" },
      ],
      by_operation: [{ operation: "search", ...figures(12, "0.01", "2") }, { operation: "fetch", ...figures(7, "0.07", "9") }],
    }
    stubDashboard(undefined, () => ok(payload))
    render(page(PROJECT_ALPHA_ID))
    const totals = await screen.findByRole("table", { name: "Usage totals" })

    expect(firstCells(totals)).toEqual(["Brave Search", "Exa", "Tavily"])
    await user.click(screen.getByRole("button", { name: "Calls" }))
    expect(firstCells(screen.getByRole("table", { name: "Usage totals" }))).toEqual(["Exa", "Brave Search", "Tavily"])
    await user.click(screen.getByRole("button", { name: "Credits" }))
    // Tied at no credits, Exa's 12 calls rank before Brave's 9.
    expect(firstCells(screen.getByRole("table", { name: "Usage totals" }))).toEqual(["Tavily", "Exa", "Brave Search"])

    await user.click(screen.getByRole("button", { name: "Operation" }))
    expect(firstCells(screen.getByRole("table", { name: "Usage breakdown" }))).toEqual(["Fetch", "Search"])
    await user.click(screen.getByRole("button", { name: "Calls" }))
    expect(firstCells(screen.getByRole("table", { name: "Usage breakdown" }))).toEqual(["Search", "Fetch"])
    await user.click(screen.getByRole("button", { name: "Cost" }))
    expect(firstCells(screen.getByRole("table", { name: "Usage breakdown" }))).toEqual(["Fetch", "Search"])
  })

  it("centers the only tick of a single-bucket timeline under its column", async () => {
    stubDashboard(undefined, () => ok({ ...dashboardPayload(), daily_buckets: dashboardPayload().daily_buckets.slice(1) }))
    render(page(PROJECT_ALPHA_ID))
    await screen.findByRole("list", { name: "Usage by provider" })
    expect(screen.getByText("Dec 13", { selector: "span" }).parentElement).toHaveClass("justify-center")
  })

  it("scrolls ?tab=cache and #usage-cache links to the cache block even when usage fails, and recovers on Retry", async () => {
    const user = userEvent.setup()
    const scrollIntoView = vi.fn()
    Element.prototype.scrollIntoView = scrollIntoView
    let usageCalls = 0
    stubDashboard(undefined, () => {
      usageCalls += 1
      return usageCalls === 1 ? err(500, { detail: "usage offline" }) : ok(dashboardPayload())
    })
    const { unmount } = render(page(PROJECT_ALPHA_ID, { entry: `/p/${PROJECT_ALPHA_ID}/usage?tab=cache` }))

    expect(await screen.findByRole("alert")).toHaveTextContent("Usage is unavailable: usage offline")
    await waitFor(() => expect(scrollIntoView).toHaveBeenCalledTimes(1))
    expect(scrollIntoView.mock.contexts[0]).toHaveProperty("id", "usage-cache")
    expect(screen.queryByRole("list", { name: "Usage by provider" })).toBeNull()

    await user.click(screen.getByRole("button", { name: "Retry" }))
    expect(await screen.findByRole("list", { name: "Usage by provider" })).toBeInTheDocument()
    unmount()

    render(page(PROJECT_ALPHA_ID, { entry: `/p/${PROJECT_ALPHA_ID}/usage?window=30d#usage-cache` }))
    await screen.findByRole("list", { name: "Usage by provider" })
    await waitFor(() => expect(scrollIntoView).toHaveBeenCalledTimes(2))
    expect(scrollIntoView.mock.contexts[1]).toHaveProperty("id", "usage-cache")
    delete (Element.prototype as Partial<Element>).scrollIntoView
  })

  it("shows ScrapeCreators local vs upstream cache savings, retries, pending metering, and 0 vs Unknown credits", async () => {
    const scUsage = {
      project_id: PROJECT_ALPHA_ID,
      generated_at: "2026-12-23T14:00:00Z",
      window: "30d",
      totals: [
        { provider: "scrapecreators", operation: "fetch", total_units: "0", event_count: 1, unit_kind: "CREDIT", cost_usd: "0", cost_estimated: false, unpriced_event_count: 0 },
        { provider: "scrapecreators", operation: "search", total_units: "0", event_count: 1, unit_kind: "CREDIT", cost_usd: null, cost_estimated: false, unpriced_event_count: 1 },
      ],
      recent_usage: [],
      summary: {
        total_calls: 2, total_cost_usd: "0", total_provider_credits: "0", providers_count: 1,
        cost_estimated: false, unpriced_calls: 1, zero_credit_calls: 1, unknown_credit_calls: 1,
        retry_count: 2, pending_metering: { count: 1, reserved_credits: "25", reserved_cost_usd: "0.047" },
      },
      by_provider: [{
        provider: "scrapecreators", calls: 2, cost_usd: "0", provider_credits: "0",
        cost_estimated: false, unpriced_calls: 1, zero_credit_calls: 1, unknown_credit_calls: 1,
        retry_count: 2, pending_metering: { count: 1, reserved_credits: "25", reserved_cost_usd: "0.047" },
      }],
      by_operation: [
        { operation: "fetch", calls: 1, cost_usd: "0", provider_credits: "0", zero_credit_calls: 1, unknown_credit_calls: 0, retry_count: 2, pending_metering: { count: 0, reserved_credits: "0", reserved_cost_usd: "0" } },
        { operation: "search", calls: 1, cost_usd: "0", provider_credits: "0", zero_credit_calls: 0, unknown_credit_calls: 1, retry_count: 0, pending_metering: { count: 1, reserved_credits: "25", reserved_cost_usd: "0.047" } },
      ],
      daily_buckets: [],
    }
    const scMetrics = metricsPayload({
      total_lookups: 4, total_hits: 2, total_misses: 2, hit_rate: 0.5,
      hits_by_tier: { url: 1, upstream: 1 }, local_hits: 1, upstream_hits: 1,
      estimated_savings_usd: "0.02068", local_savings_usd: "0.00188", upstream_savings_usd: "0.01880",
      avg_hit_latency_ms: 57, avg_local_hit_latency_ms: 4, avg_upstream_hit_latency_ms: 110,
      quota_calls_avoided: 2,
    })
    stubDashboard(() => ok(scMetrics), () => ok(scUsage))
    render(page(PROJECT_ALPHA_ID))

    const strip = await screen.findByTestId("usage-metering-strip")
    expect(strip).toHaveTextContent("Retries: 2")
    expect(strip).toHaveTextContent("Pending metering: 1 hold (25 cr reserved, ~$0.047)")
    expect(strip).toHaveTextContent("Confirmed 0-credit calls: 1")
    expect(strip).toHaveTextContent("Unknown credit calls: 1")

    expect(stat("Cache hits")).toHaveTextContent("1 local, 1 upstream")
    expect(stat("Estimated cache savings")).toHaveTextContent("$0.0019 local · $0.02 upstream · estimate, not invoice reduction")
    expect(screen.getByText("Est. local cache avoided")).toBeInTheDocument()
    expect(screen.getByText("Est. upstream cache avoided")).toBeInTheDocument()
    expect(screen.getAllByText("Upstream cache").length).toBeGreaterThanOrEqual(1)

    const totalsTable = screen.getByRole("table", { name: "Usage totals" })
    const fetchRow = within(totalsTable).getByText("Fetch").closest("tr")!
    const searchRow = within(totalsTable).getByText("Search").closest("tr")!
    expect(within(fetchRow).getByText("$0.00")).toBeInTheDocument()
    expect(within(fetchRow).getByText("0")).toBeInTheDocument()
    expect(within(searchRow).getByText("—")).toBeInTheDocument()
    expect(within(searchRow).getByText("Unknown")).toBeInTheDocument()
  })
})
