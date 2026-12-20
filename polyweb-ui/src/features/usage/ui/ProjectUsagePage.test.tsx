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
const CACHE_PATH = `/api/v1/projects/${PROJECT_ALPHA_ID}/cache/metrics`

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
    summary: { total_calls: 4, total_cost_usd: "0", total_provider_credits: "12", providers_count: 1, cost_estimated: false, unpriced_calls: 4 },
    by_provider: [{ provider, calls: 4, cost_usd: "0", provider_credits: "12" }],
    by_operation: [{ operation: "search", calls: 4, cost_usd: "0", provider_credits: "12" }],
    daily_buckets: [],
  }
}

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

function page(
  projectId: string,
  { entry = `/p/${projectId}/usage`, permissions = PROJECT_ADMIN_PERMISSIONS }: { entry?: string; permissions?: readonly string[] } = {},
) {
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

const stat = (label: string): HTMLElement => screen.getByText(label, { selector: "dt" }).parentElement as HTMLElement
const headline = (): HTMLElement => screen.getByRole("list", { name: "Usage by provider" }).previousElementSibling as HTMLElement
const urls = (stub: { requests: RecordedRequest[] }, path: string): string[] => stub.requests.map((req) => req.url).filter((url) => url.startsWith(path))
const shareBar = (item: HTMLElement): HTMLElement | null => item.querySelector("div[aria-hidden='true'] > span")

describe("ProjectUsagePage", () => {
  afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals() })

  it("shows this project's totals with each unit kind in its own column", async () => {
    installFetchStub((req) =>
      req.url === `${USAGE_PATH}?window=30d`
        ? ok(usagePayload(PROJECT_ALPHA_ID))
        : err(404, null)
    )
    render(page(PROJECT_ALPHA_ID))

    expect(screen.getByRole("heading", { name: "Usage" })).toBeInTheDocument()
    expect(screen.getByText("What this project's calls used, per provider")).toBeInTheDocument()
    expect(screen.queryByText(/Provider usage/)).toBeNull()
    const totals = await screen.findByRole("table", { name: "Usage totals" })
    expect(within(totals).getAllByRole("columnheader").map((cell) => cell.textContent)).toEqual([
      "Provider",
      "Operation",
      "Share",
      "Calls",
      "Cost",
      "Provider credits",
    ])
    expect(within(totals).getByRole("columnheader", { name: "Provider credits" })).toHaveAttribute(
      "title",
      "Credits the provider deducted, in its own unit"
    )
    expect(within(totals).getByText("Tavily")).toBeInTheDocument()
    expect(within(totals).getByText("4")).toBeInTheDocument()
    expect(within(totals).getByText("12")).toBeInTheDocument()
    expect(stat("Live upstream calls")).toHaveTextContent("12 provider credits")
    expect(stat("Live upstream calls")).not.toHaveTextContent("$0.00 spent")
    expect(within(screen.getByRole("group", { name: "Usage time window" })).getByRole("button", { name: "30d" })).toHaveAttribute("aria-pressed", "true")
  })

  it("reads usage and cache metrics on one 30-day window and refreshes both on window, provider, and refresh changes", async () => {
    const user = userEvent.setup()
    const stub = installFetchStub((req) => {
      if (req.url.startsWith(CACHE_PATH)) return ok(metricsPayload())
      if (req.url.startsWith(USAGE_PATH)) return ok(dashboardPayload())
      return err(404, null)
    })
    render(page(PROJECT_ALPHA_ID))

    await screen.findByRole("table", { name: "Usage totals" })
    const providers = screen.getByRole("list", { name: "Usage by provider" })
    expect(headline()).toHaveTextContent("Estimated ~$0.0819 live calls, 3 providers, partly estimated from catalog prices, 4 calls without a known price")
    const ranked = within(providers).getAllByRole("listitem")
    expect(ranked[0]).toHaveTextContent(/Brave Search\s*9 calls\s*\$0\.045/)
    expect(ranked[1]).toHaveTextContent(/Exa\s*6 calls\s*\$0\.035/)
    expect(ranked[2]).toHaveTextContent(/Tavily\s*4 calls\s*\$0\.00\s*0\.0% of cost/)
    expect(shareBar(ranked[0]!)).toHaveStyle({ width: "56.25%" })
    expect(shareBar(ranked[2]!)).toHaveStyle({ width: "0%" })
    expect(screen.getByText("Dec 12", { selector: "span" }).parentElement).toHaveClass("justify-between")

    expect(urls(stub, USAGE_PATH)).toEqual([`${USAGE_PATH}?window=30d`])
    expect(urls(stub, CACHE_PATH)).toEqual([`${CACHE_PATH}?window=30d`])
    await waitFor(() => expect(stat("Processed calls")).toHaveTextContent("34"))
    expect(stat("Processed calls")).toHaveTextContent("15 cached, 19 live")
    expect(stat("Cache hits")).toHaveTextContent("15")
    expect(stat("Cache hits")).toHaveTextContent("75.0% hit rate")
    expect(stat("Live upstream calls")).toHaveTextContent("19")
    expect(stat("Live upstream calls")).toHaveTextContent("Estimated ~$0.08 spent")
    expect(stat("Estimated cache savings")).toHaveTextContent("$0.05")
    expect(stat("Cache speed")).toHaveTextContent("17.5x faster")
    expect(stat("Cache speed")).toHaveTextContent("12 ms hit vs 210 ms live")
    expect(within(screen.getByRole("list", { name: "Spend" })).getAllByRole("listitem").map((item) => item.textContent)).toEqual([
      "Paid upstream$0.0862%", "Avoided by cache$0.0538%",
    ])
    expect(within(screen.getByRole("list", { name: "Traffic" })).getAllByRole("listitem").map((item) => item.textContent)).toEqual([
      "Exact cache (L1)1029%", "Semantic cache (L2)515%", "Live upstream1956%",
    ])
    expect(screen.getByRole("list", { name: "Retrieval tier breakdown" })).toBeInTheDocument()

    await user.click(within(screen.getByRole("group", { name: "Usage time window" })).getByRole("button", { name: "7d" }))
    await waitFor(() => expect(urls(stub, USAGE_PATH)).toContain(`${USAGE_PATH}?window=7d`))
    expect(urls(stub, CACHE_PATH)).toContain(`${CACHE_PATH}?window=7d`)
    await screen.findByRole("table", { name: "Usage totals" })
    await waitFor(() => expect(stat("Processed calls")).toHaveTextContent("34"))

    await user.click(within(screen.getByRole("group", { name: "Usage metric" })).getByRole("button", { name: "Calls" }))
    expect(headline()).toHaveTextContent(/^1919 live calls, 3 providers, \$0\.08 spent$/)
    expect(screen.getByRole("heading", { name: "Daily calls" })).toBeInTheDocument()
    const column = screen.getByRole("button", { name: "Dec 13: 4 live, 12 cached (75.0% cached)" })
    fireEvent.focus(column)
    expect(screen.getByText("Dec 13: 4 live, 12 cached (75.0% cached)")).toBeInTheDocument()
    await user.click(column)
    expect(column).toHaveAttribute("aria-pressed", "true")
    await user.click(within(screen.getByRole("group", { name: "Usage metric" })).getByRole("button", { name: "Credits" }))
    expect(screen.getByRole("heading", { name: "Daily credits" })).toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Dec 13: 4 credits" })).toHaveAttribute("aria-pressed", "false")
    await user.click(within(screen.getByRole("group", { name: "Usage metric" })).getByRole("button", { name: "Cost" }))
    await user.click(screen.getByRole("combobox", { name: "Provider filter" }))
    await user.click(screen.getByRole("option", { name: "Exa" }))
    await waitFor(() => expect(urls(stub, USAGE_PATH)).toContain(`${USAGE_PATH}?window=7d&provider=exa`))
    await screen.findByRole("table", { name: "Usage totals" })
    expect(screen.getByText(/Cache figures cover every provider/)).toBeInTheDocument()
    expect(screen.queryByRole("heading", { name: "Spend and traffic" })).toBeNull()
    expect(screen.queryByText("Saved by cache")).toBeNull()
    expect(stat("Processed calls")).toHaveTextContent("Live calls only")
    expect(stat("Cache hits")).toHaveTextContent("No cache figures for this view")
    expect(stat("Estimated cache savings")).toHaveTextContent("—")
    expect(stat("Cache speed")).toHaveTextContent("—")

    const usageBefore = urls(stub, USAGE_PATH).length
    const cacheBefore = urls(stub, CACHE_PATH).length
    await user.click(screen.getByRole("button", { name: "Refresh" }))
    await waitFor(() => expect(urls(stub, USAGE_PATH)).toHaveLength(usageBefore + 1))
    expect(urls(stub, CACHE_PATH)).toHaveLength(cacheBefore + 1)
  })

  it("omits cache figures cleanly when the caller lacks settings.read or the cache read fails, without flashing during load", async () => {
    const noCache = PROJECT_MEMBER_PERMISSIONS.filter((p) => p !== "settings.read")
    const stub = installFetchStub((req) => (req.url.startsWith(USAGE_PATH) ? ok(dashboardPayload()) : err(503, { detail: "down" })))
    const { unmount } = render(page(PROJECT_ALPHA_ID, { entry: `/p/${PROJECT_ALPHA_ID}/usage?provider=all`, permissions: noCache }))

    await screen.findByRole("table", { name: "Usage totals" })
    expect(urls(stub, USAGE_PATH)).toEqual([`${USAGE_PATH}?window=30d`])
    expect(urls(stub, CACHE_PATH)).toEqual([])
    expect(screen.queryByRole("heading", { name: "Spend and traffic" })).toBeNull()
    expect(screen.queryByText("Saved by cache")).toBeNull()
    expect(screen.getByRole("button", { name: "Dec 13: $0.02 spent" })).toBeInTheDocument()
    expect(stat("Processed calls")).toHaveTextContent("19")
    expect(stat("Processed calls")).toHaveTextContent("Live calls only")
    expect(stat("Estimated cache savings")).toHaveTextContent("—")
    expect(stat("Estimated cache savings")).toHaveTextContent("No cache figures for this view")
    unmount()

    const pendingCache = deferred<Response>()
    const adminStub = installFetchStub((req) => (req.url.startsWith(USAGE_PATH) ? ok(dashboardPayload()) : req.url.startsWith(CACHE_PATH) ? pendingCache.promise : err(404, null)))
    render(page(PROJECT_ALPHA_ID))

    await screen.findByRole("table", { name: "Usage totals" })
    expect(stat("Processed calls")).toHaveTextContent("Loading cache figures…")
    expect(stat("Processed calls")).not.toHaveTextContent("Live calls only")
    expect(stat("Cache hits")).toHaveTextContent("Loading cache figures…")
    expect(stat("Cache hits")).not.toHaveTextContent("No cache figures for this view")

    pendingCache.resolve(err(503, { detail: "down" }))
    await waitFor(() => expect(stat("Processed calls")).toHaveTextContent("Live calls only"))
    expect(urls(adminStub, CACHE_PATH)).toEqual([`${CACHE_PATH}?window=30d`])
    expect(stat("Processed calls")).toHaveTextContent("19")
    expect(stat("Cache hits")).toHaveTextContent("No cache figures for this view")
  })

  it("shows <1 ms in Cache speed captions when average hit latency is sub-millisecond", async () => {
    installFetchStub((req) => {
      if (req.url.startsWith(CACHE_PATH)) {
        return ok(metricsPayload({ avg_hit_latency_ms: 0.58, avg_miss_latency_ms: 37.2, speedup_factor: 64.1 }))
      }
      if (req.url.startsWith(USAGE_PATH)) return ok(dashboardPayload())
      return err(404, null)
    })
    render(page(PROJECT_ALPHA_ID))

    await waitFor(() => expect(stat("Cache speed")).toHaveTextContent("64.1x faster"))
    expect(stat("Cache speed")).toHaveTextContent("<1 ms hit vs 37 ms live")
  })

  it("centers the only tick of a single-bucket timeline under its column", async () => {
    installFetchStub((req) => {
      if (req.url.startsWith(CACHE_PATH)) return ok(metricsPayload({ timeline: [] }))
      if (req.url.startsWith(USAGE_PATH)) return ok({ ...dashboardPayload(), daily_buckets: [dashboardPayload().daily_buckets[1]] })
      return err(404, null)
    })
    render(page(PROJECT_ALPHA_ID))

    const tick = await screen.findByText("Dec 13", { selector: "span" })
    expect(tick.parentElement).toHaveClass("justify-center")
  })

  it("breaks the window down by provider, operation, or day with cache columns per day", async () => {
    const user = userEvent.setup()
    installFetchStub((req) => {
      if (req.url.startsWith(CACHE_PATH)) return ok(metricsPayload())
      if (req.url.startsWith(USAGE_PATH)) return ok(dashboardPayload())
      return err(404, null)
    })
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
      "Day", "Share", "Calls", "Cache hits", "Cost", "Avoided", "Provider credits",
    ])
    expect(within(days).getAllByRole("row").slice(1).map((row) => row.textContent)).toEqual([
      "Dec 1325.0%41280%$0.02$0.044", "Dec 1275.0%150$0.06—8",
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
      if (req.url.startsWith(USAGE_PATH)) {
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
      }
      return err(404, null)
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
  })

  it("links to Activity from the page header instead of repeating the recent call ledger", async () => {
    installFetchStub((req) => (req.url.startsWith(USAGE_PATH) ? ok(usagePayload(PROJECT_ALPHA_ID)) : err(404, null)))
    render(page(PROJECT_ALPHA_ID))

    await screen.findByRole("table", { name: "Usage totals" })
    const link = screen.getByRole("link", { name: "See every call in Activity" })
    expect(link).toHaveAttribute("href", `/p/${PROJECT_ALPHA_ID}/activity`)
    expect(link.className).toContain("h-6")
    expect(link.closest("section[aria-labelledby]")).toBeNull()
    expect(screen.queryByRole("table", { name: "Recent usage" })).toBeNull()
    expect(screen.queryByText("210ms")).toBeNull()
  })

  it("adds a total row that sums each unit column on its own", async () => {
    installFetchStub((req) =>
      req.url.startsWith(USAGE_PATH)
        ? ok({
            project_id: PROJECT_ALPHA_ID,
            totals: [
              { provider: "exa", operation: "search", total_units: "0.035", event_count: 6, unit_kind: "USD" },
              { provider: "brave", operation: "search", total_units: "9", event_count: 9, unit_kind: "REQUEST" },
            ],
            recent_usage: [],
            generated_at: "x",
          })
        : err(404, null)
    )
    render(page(PROJECT_ALPHA_ID))

    const totals = await screen.findByRole("table", { name: "Usage totals" })
    expect(within(totals).getAllByRole("columnheader").map((cell) => cell.textContent)).toEqual([
      "Provider",
      "Operation",
      "Share",
      "Calls",
      "Cost",
    ])
    const totalRow = within(totals).getByText("Total").closest("tr")!
    expect(within(totalRow).queryByText("Known cost")).not.toBeInTheDocument()
    const brave = within(totals).getByText("Brave Search").closest("tr")!
    expect(within(brave).getAllByText("—").some((cell) => cell.className.includes("text-[var(--muted)]"))).toBe(true)
    expect(within(totalRow).getByText("15")).toBeInTheDocument()
    expect(within(totalRow).getByText("$0.035")).toBeInTheDocument()
  })

  it("shows estimated costs beside a legacy server's reported dollars", async () => {
    installFetchStub((req) =>
      req.url.startsWith(USAGE_PATH)
        ? ok({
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
        : err(404, null)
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

  it("shows the empty state in the totals table and retries a failed usage read", async () => {
    const user = userEvent.setup()
    let fail = true
    installFetchStub((req) => {
      if (!req.url.startsWith(USAGE_PATH)) return err(404, null)
      if (fail) { fail = false; return err(503, { detail: "ledger offline" }) }
      return ok({ project_id: PROJECT_ALPHA_ID, totals: [], recent_usage: [], generated_at: "x" })
    })
    render(page(PROJECT_ALPHA_ID))

    expect(await screen.findByRole("alert")).toHaveTextContent(/Usage is unavailable/)
    await user.click(screen.getByRole("button", { name: "Retry" }))
    expect(await screen.findAllByText("No usage recorded for this project yet")).toHaveLength(1)
  })

  it("aborts the old project's read on a switch and ignores its late result", async () => {
    const alpha = deferred<Response>()
    const stub = installFetchStub((req) => {
      if (!req.url.includes("/usage")) return err(404, null)
      return req.url.includes(PROJECT_ALPHA_ID) ? alpha.promise : ok(usagePayload(PROJECT_BETA_ID, "exa"))
    })
    const view = render(page(PROJECT_ALPHA_ID))
    view.rerender(page(PROJECT_BETA_ID))

    expect(stub.requests[0]?.signal?.aborted).toBe(true)
    const totals = await screen.findByRole("table", { name: "Usage totals" })
    expect(within(totals).getByText("Exa")).toBeInTheDocument()

    alpha.resolve(ok(usagePayload(PROJECT_ALPHA_ID)))
    await alpha.promise
    expect(within(totals).queryByText("Tavily")).toBeNull()
  })

  it("opens the read-only Cache tab from ?tab=cache for members and switches back to Provider totals", async () => {
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {})
    const user = userEvent.setup()
    installFetchStub((req) => {
      if (req.url.includes("/cache/metrics")) return ok(metricsPayload({ categories: [] }))
      if (req.url.includes("/cache/entries")) return ok({ items: [], total: 0 })
      return req.url === `${USAGE_PATH}?window=30d` ? ok(usagePayload(PROJECT_ALPHA_ID)) : err(404, null)
    })

    render(page(PROJECT_ALPHA_ID, { entry: `/p/${PROJECT_ALPHA_ID}/usage?tab=cache`, permissions: PROJECT_MEMBER_PERMISSIONS }))

    expect(screen.getByRole("tab", { name: "Cache" })).toHaveAttribute("aria-selected", "true")
    expect(await screen.findByText("75.0%")).toBeInTheDocument()
    expect(screen.getByRole("heading", { name: "Cache performance" })).toBeInTheDocument()
    expect(screen.queryByRole("button", { name: /clear|purge|delete|pin/i })).toBeNull()

    await user.click(screen.getByRole("tab", { name: "Provider totals" }))
    expect(await screen.findByRole("table", { name: "Usage totals" })).toBeInTheDocument()
    expect(consoleError).not.toHaveBeenCalled()
  })
})
