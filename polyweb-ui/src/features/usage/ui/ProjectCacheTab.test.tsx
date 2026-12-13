import { afterEach, describe, expect, it, vi } from "vitest"
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { err, installFetchStub, ok } from "@/test/fetchMock"
import { PROJECT_ALPHA_ID } from "@/test/accessFixtures"
import { ProjectCacheTab } from "./ProjectCacheTab"

function metricsFixture(overrides: Record<string, unknown> = {}) {
  return {
    window_hours: 24, total_lookups: 20, total_hits: 15, total_misses: 5, total_bypasses: 1, hit_rate: 0.76,
    hits_by_tier: { exact: 10, hybrid: 5 }, estimated_savings_usd: "0.05", quota_calls_avoided: 15,
    avg_hit_latency_ms: 12, avg_miss_latency_ms: 210, speedup_factor: 17.5,
    storage_entries: 42, storage_bytes: 2048, max_cache_bytes: 536_870_912, head_hit_share: 0.68, one_hit_tail_ratio: 0.24,
    categories: [
      { category: "semi_static", entries: 12, pinned_entries: 2, payload_bytes: 1024, hits: 9, misses: 3, hit_rate: 0.75, avg_ttl_seconds: 3600 },
      { category: "realtime", entries: 0, pinned_entries: 0, payload_bytes: 0, hits: 0, misses: 2, hit_rate: 0, avg_ttl_seconds: 0 },
    ],
    timeline: [
      { bucket_start: "2026-12-13T10:00:00Z", exact_hits: 12, semantic_hits: 0, bm25_hits: 0, hybrid_hits: 0, url_hits: 0, misses: 3, bypasses: 0, hit_rate: 0.8, savings_usd: "0.04" },
      { bucket_start: "2026-12-13T11:00:00Z", exact_hits: 3, semantic_hits: 0, bm25_hits: 0, hybrid_hits: 0, url_hits: 0, misses: 2, bypasses: 0, hit_rate: 0.6, savings_usd: "0.01" },
    ],
    active_backend: "sqlite", active_retrieval_mode: "exact_only", generated_at: "2026-12-13T11:05:00Z",
    ...overrides,
  }
}

function entryFixture(overrides: Record<string, unknown> = {}) {
  return {
    entry_id: "aaaa1111bbbb2222", kind: "search", label: "python asyncio", scope: "project:acc-1:alpha",
    provider: "tavily", category: "semi_static", sub_category: null, pinned: false, hit_count: 7,
    payload_bytes: 2048, age_seconds: 120, created_at: "2026-12-13T10:00:00Z",
    expires_at: "2026-12-13T11:00:00Z", last_accessed_at: "2026-12-13T10:02:00Z",
    ...overrides,
  }
}

describe("ProjectCacheTab", () => {
  afterEach(() => {
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
  })

  it("renders KPIs, interactive timeline pinning, ranked tiers without progressbar roles, volatility table, and window reload", async () => {
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {})
    const user = userEvent.setup()
    let metricCalls = 0
    const stub = installFetchStub((req) => {
      if (req.url.includes("/cache/entries")) return ok({ items: [], total: 0 })
      metricCalls += 1
      return ok(metricsFixture({ hit_rate: metricCalls === 1 ? 0.76 : metricCalls === 2 ? 0.78 : 0.82 }))
    })

    render(<ProjectCacheTab accountId="acc-1" projectId={PROJECT_ALPHA_ID} canReadCache />)

    expect(await screen.findByText("76.0%")).toBeInTheDocument()
    expect(screen.getByText("15 hits, 5 live")).toBeInTheDocument()
    expect(screen.getByText("$0.05")).toBeInTheDocument()
    expect(screen.getByText("17.5x faster")).toBeInTheDocument()
    expect(screen.getByText("12 ms hit vs 210 ms live")).toBeInTheDocument()
    expect(screen.getByText("2.0 KB of 512.0 MB")).toBeInTheDocument()
    expect(screen.getByText("SQLite, exact only retrieval")).toBeInTheDocument()
    expect(screen.queryByText(/semi_static|exact_only/)).toBeNull()
    expect(document.querySelector('[role="progressbar"]')).toBeNull()

    const tierList = screen.getByRole("list", { name: "Retrieval tier breakdown" })
    expect(within(tierList).getByText("Exact")).toBeInTheDocument()
    expect(within(tierList).getByText("Hybrid")).toBeInTheDocument()

    const bar = screen.getByRole("button", { name: /12 cached, 3 live \(80\.0%, \$0\.04 saved\)/ })
    fireEvent.focus(bar)
    expect(screen.getByText(/12 cached, 3 live \(80\.0%, \$0\.04 saved\)/)).toBeInTheDocument()
    await user.click(bar)
    expect(bar).toHaveAttribute("aria-pressed", "true")
    fireEvent.blur(bar)
    expect(screen.getByText(/12 cached, 3 live \(80\.0%, \$0\.04 saved\)/)).toBeInTheDocument()
    await user.click(bar)
    fireEvent.blur(bar)
    expect(screen.getByText("15 cached, 5 live")).toBeInTheDocument()

    const table = screen.getByRole("table", { name: "Cache volatility categories" })
    expect(within(table).getByText("Semi-static")).toBeInTheDocument()
    expect(within(table).getByText("1h")).toBeInTheDocument()
    expect(within(table).getByText("Bypassed")).toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "7d" }))
    expect(await screen.findByText("78.0%")).toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Refresh" }))
    expect(await screen.findByText("82.0%")).toBeInTheDocument()

    expect(stub.requests.filter((req) => req.url.includes("/cache/metrics")).map((req) => req.url)).toEqual([
      `/api/v1/projects/${PROJECT_ALPHA_ID}/cache/metrics?window_hours=24`,
      `/api/v1/projects/${PROJECT_ALPHA_ID}/cache/metrics?window_hours=168`,
      `/api/v1/projects/${PROJECT_ALPHA_ID}/cache/metrics?window_hours=168`,
    ])
    expect(consoleError).not.toHaveBeenCalled()
  })

  it("handles zeroed category rows, sub-1x speedup fallback, empty/single-bucket timeline, and retryable errors cleanly", async () => {
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {})
    const user = userEvent.setup()
    let metricCalls = 0
    const zeroRow = (category: string) => ({ category, entries: 0, pinned_entries: 0, payload_bytes: 0, hits: 0, misses: 0, hit_rate: 0, avg_ttl_seconds: 0 })
    installFetchStub((req) => {
      if (req.url.includes("/cache/entries")) return ok({ items: [], total: 0 })
      metricCalls += 1
      if (metricCalls === 1) return err(503, { detail: "cache offline" })
      if (metricCalls === 2) return ok(metricsFixture({ total_lookups: 0, total_hits: 0, total_misses: 0, hit_rate: 0, speedup_factor: null, categories: ["realtime", "dynamic", "semi_static", "evergreen"].map(zeroRow), timeline: [] }))
      return ok(metricsFixture({
        total_lookups: 5, total_hits: 4, total_misses: 1, hit_rate: 0.8, speedup_factor: 0.5, avg_hit_latency_ms: 12,
        timeline: [{ bucket_start: "2026-12-13T10:00:00Z", exact_hits: 4, misses: 1, savings_usd: "0.02" }],
      }))
    })

    render(<ProjectCacheTab accountId="acc-1" projectId={PROJECT_ALPHA_ID} canReadCache />)

    expect(await screen.findByRole("alert")).toHaveTextContent(/Cache analytics are unavailable/)
    await user.click(screen.getByRole("button", { name: "Retry" }))
    expect(await screen.findByText("No cache lookups in this window")).toBeInTheDocument()
    expect(screen.getByText("No stored cache entries yet")).toBeInTheDocument()
    expect(screen.getByText("No cached entries yet")).toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "Refresh" }))
    expect(await screen.findByRole("button", { name: /4 cached, 1 live \(80\.0%, \$0\.02 saved\)/ })).toBeInTheDocument()
    expect(screen.queryByText(/0\.5x faster/)).toBeNull()
    expect(screen.getByText("12 ms")).toBeInTheDocument()
    expect(consoleError).not.toHaveBeenCalled()
  })

  it("isolates members to read-only analytics and entries without write controls and skips reads without settings.read", async () => {
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {})
    const stub = installFetchStub((req) =>
      req.url.includes("/cache/entries") ? ok({ items: [entryFixture()], total: 1 }) : ok(metricsFixture())
    )

    const view = render(<ProjectCacheTab accountId="acc-1" projectId={PROJECT_ALPHA_ID} canReadCache />)
    expect(await screen.findByText("76.0%")).toBeInTheDocument()
    expect(await screen.findByRole("table", { name: "Cached entries" })).toBeInTheDocument()
    expect(screen.queryByRole("button", { name: /clear|purge|delete|pin|unpin|sweep/i })).toBeNull()
    expect(screen.getByRole("combobox", { name: "Pinned" })).toBeInTheDocument()
    const requestCount = stub.requests.length

    view.rerender(<ProjectCacheTab accountId="acc-1" projectId={PROJECT_ALPHA_ID} canReadCache={false} />)
    expect(screen.getByText("Cache analytics unavailable")).toBeInTheDocument()
    expect(stub.requests).toHaveLength(requestCount)
    expect(consoleError).not.toHaveBeenCalled()
  })

  it("filters, disambiguates duplicate entries, handles empty-filter recovery, and paginates", async () => {
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {})
    const user = userEvent.setup()
    const dupes = [
      entryFixture({ entry_id: "aaaa1111bbbb2222", pinned: true, hit_count: 7 }),
      entryFixture({ entry_id: "cccc3333dddd4444", kind: "fetch", provider: "exa", category: "evergreen", pinned: false, hit_count: 2, payload_bytes: 4096, age_seconds: 600, expires_at: "2026-12-13T10:05:00Z" }),
    ]
    const stub = installFetchStub((req) => {
      if (req.url.includes("/cache/metrics")) return ok(metricsFixture())
      if (req.url.includes("query_filter=nomatch")) return ok({ items: [], total: 0 })
      return ok({ items: dupes, total: 30 })
    })

    render(<ProjectCacheTab accountId="acc-1" projectId={PROJECT_ALPHA_ID} canReadCache />)

    const table = await screen.findByRole("table", { name: "Cached entries" })
    expect(within(table).getByText("Key aaaa1111")).toBeInTheDocument()
    expect(within(table).getByText("Key cccc3333")).toBeInTheDocument()
    expect(within(table).getByText("Pinned")).toBeInTheDocument()
    expect(within(table).getByText("58m left")).toBeInTheDocument()
    expect(within(table).getByText("Expired")).toBeInTheDocument()
    expect(screen.getByText("Showing 1–2 of 30 entries")).toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "Next" }))
    expect(await screen.findByText("Showing 26–27 of 30 entries")).toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Previous" }))
    expect(await screen.findByText("Showing 1–2 of 30 entries")).toBeInTheDocument()

    await user.click(screen.getByRole("combobox", { name: "Operation" }))
    await user.click(screen.getByRole("option", { name: "Fetch" }))
    await user.click(screen.getByRole("combobox", { name: "Category" }))
    await user.click(screen.getByRole("option", { name: "Evergreen" }))
    await user.click(screen.getByRole("combobox", { name: "Pinned" }))
    await user.click(screen.getByRole("option", { name: "Pinned only" }))
    await user.type(screen.getByLabelText("Filter cached entries by query or URL"), "nomatch{Enter}")

    expect(await screen.findByText("No entries match these filters")).toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Clear filters" }))
    expect(await screen.findByText("Key aaaa1111")).toBeInTheDocument()

    const entryUrls = stub.requests.filter((r) => r.url.includes("/cache/entries")).map((r) => r.url)
    expect(entryUrls.some((u) => u.includes("offset=25"))).toBe(true)
    expect(entryUrls.some((u) => u.includes("kind=fetch") && u.includes("category=evergreen") && u.includes("pinned_only=true") && u.includes("query_filter=nomatch"))).toBe(true)
    expect(consoleError).not.toHaveBeenCalled()
  })

  it("lets project admins pin, unpin, delete, sweep expired, and confirm cache and volatility clears", async () => {
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {})
    const user = userEvent.setup()
    let pinned = false
    const cleanup = (purged_removed = 5, expired_removed = 2) => ({
      expired_removed, evicted_removed: 0, purged_removed, vector_removed: 0,
      freed_bytes: 1024, remaining_entries: 1, remaining_bytes: 512, ran_at: "2026-12-13T11:06:00Z",
    })
    const stub = installFetchStub((req) => {
      if (req.url.includes("/cache/metrics")) return ok(metricsFixture())
      if (req.method === "GET" && req.url.includes("/cache/entries")) return ok({ items: [entryFixture({ entry_id: "e1", pinned })], total: 1 })
      if (req.method === "PATCH") { pinned = Boolean((req.body as { pinned?: boolean })?.pinned); return ok({ entry_id: "e1", pinned }) }
      if (req.method === "DELETE" && req.url.includes("/entries/")) return ok({ entry_id: "e1", deleted: true })
      if (req.method === "POST" && req.url.includes("/cleanup")) return ok(cleanup(0, 2))
      return ok(cleanup(5, 0))
    })

    render(<ProjectCacheTab accountId="acc-1" projectId={PROJECT_ALPHA_ID} canReadCache canWriteCache />)

    await screen.findByRole("table", { name: "Cached entries" })
    expect(screen.queryByRole("button", { name: "Clear Realtime entries" })).toBeNull()

    await user.click(screen.getByRole("button", { name: "Pin python asyncio (Tavily, Search)" }))
    expect(await screen.findByText("Entry pinned")).toBeInTheDocument()
    expect(await screen.findByRole("button", { name: "Unpin python asyncio (Tavily, Search)" })).toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "Delete python asyncio (Tavily, Search)" }))
    expect(await screen.findByText("Entry deleted")).toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "Sweep expired" }))
    expect(await screen.findByText("Removed 2 expired entries")).toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "Clear cache" }))
    const clearDialog = await screen.findByRole("dialog", { name: "Clear project cache?" })
    await user.click(within(clearDialog).getByRole("checkbox", { name: /^Include pinned entries/ }))
    await user.click(within(clearDialog).getByRole("button", { name: "Clear cache" }))
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull())
    expect(await screen.findByText("Cleared 5 cached entries")).toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "Clear Semi-static entries" }))
    const volDialog = await screen.findByRole("dialog", { name: "Clear Semi-static entries?" })
    await user.click(within(volDialog).getByRole("checkbox", { name: /^Include pinned entries/ }))
    await user.click(within(volDialog).getByRole("button", { name: "Clear entries" }))
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull())

    expect(stub.requests).toEqual(expect.arrayContaining([
      expect.objectContaining({ method: "PATCH", url: `/api/v1/projects/${PROJECT_ALPHA_ID}/cache/entries/e1?kind=search`, body: { pinned: true } }),
      expect.objectContaining({ method: "DELETE", url: `/api/v1/projects/${PROJECT_ALPHA_ID}/cache/entries/e1?kind=search` }),
      expect.objectContaining({ method: "POST", url: `/api/v1/projects/${PROJECT_ALPHA_ID}/cache/cleanup` }),
      expect.objectContaining({ method: "DELETE", url: `/api/v1/projects/${PROJECT_ALPHA_ID}/cache?include_pinned=true` }),
      expect.objectContaining({ method: "DELETE", url: `/api/v1/projects/${PROJECT_ALPHA_ID}/cache?category=semi_static&include_pinned=true` }),
    ]))
    expect(consoleError).not.toHaveBeenCalled()
  })
})
