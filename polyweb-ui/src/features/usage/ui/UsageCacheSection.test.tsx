import { useCallback } from "react"
import { afterEach, describe, expect, it, vi } from "vitest"
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { MemoryRouter } from "react-router"
import { getProjectCacheMetrics } from "@/domains/cache"
import { useScopedResource } from "@/shared/lib/useScopedResource"
import { deferred, err, installFetchStub, ok } from "@/test/fetchMock"
import { PROJECT_ALPHA_ID } from "@/test/accessFixtures"
import { useCacheEntries } from "../model/useCacheEntries"
import { UsageCacheSection } from "./UsageCacheSection"

/** The page's wiring: one metrics read and the entries controller feed the section. */
function WiredSection({ canReadCache, canWriteCache }: { canReadCache: boolean; canWriteCache?: boolean }) {
  const load = useCallback((signal: AbortSignal) => getProjectCacheMetrics(PROJECT_ALPHA_ID, "24h", signal), [])
  const metrics = useScopedResource({ scopeKey: "cache-metrics", load, enabled: canReadCache })
  const entries = useCacheEntries("acc-1", PROJECT_ALPHA_ID, canReadCache, () => void metrics.reload())
  return <MemoryRouter><UsageCacheSection projectId={PROJECT_ALPHA_ID} metrics={metrics} entriesCtrl={entries} canReadCache={canReadCache} canWriteCache={canWriteCache} /></MemoryRouter>
}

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
    active_backend: "sqlite", active_retrieval_mode: "exact_only", active_scope: "project", generated_at: "2026-12-13T11:05:00Z",
    ...overrides,
  }
}

function entryFixture(overrides: Record<string, unknown> = {}) {
  return {
    entry_id: "aaaa1111bbbb2222", kind: "search", label: "python asyncio", scope: "project:acc-1:alpha",
    provider: "tavily", category: "semi_static", sub_category: null, pinned: false, hit_count: 7,
    payload_bytes: 2048, age_seconds: 120, cached_limit: null, max_chars: null, created_at: "2026-12-13T10:00:00Z",
    expires_at: "2026-12-13T11:00:00Z", last_accessed_at: "2026-12-13T10:02:00Z",
    ...overrides,
  }
}

const cleanupPayload = (purged_removed = 5, expired_removed = 2, evicted_removed = 0) => ({
  expired_removed, evicted_removed, purged_removed, vector_removed: 0,
  freed_bytes: 1024, remaining_entries: 1, remaining_bytes: 512, ran_at: "2026-12-13T11:06:00Z",
})

async function pickOption(user: ReturnType<typeof userEvent.setup>, name: string, option: string) {
  await user.click(screen.getByRole("combobox", { name }))
  await user.click(screen.getByRole("option", { name: option }))
}

describe("UsageCacheSection", () => {
  afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals() })

  it("retries a failed metrics read, explains the account-shared scope, and disables writes on an empty cache", async () => {
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {})
    const user = userEvent.setup()
    let metricCalls = 0
    const zeroRow = (category: string) => ({ category, entries: 0, pinned_entries: 0, payload_bytes: 0, hits: 0, misses: 0, hit_rate: 0, avg_ttl_seconds: 0 })
    const stub = installFetchStub((req) => {
      if (req.url.includes("/cache/entries")) return ok({ items: [], total: 0 })
      metricCalls += 1
      return metricCalls === 1 ? err(503, { detail: "cache offline" }) : ok(metricsFixture({ total_lookups: 0, total_hits: 0, storage_entries: 0, active_scope: "account", categories: ["realtime", "dynamic", "semi_static", "evergreen"].map(zeroRow), timeline: [] }))
    })
    const view = render(<WiredSection canReadCache canWriteCache />)
    expect(await screen.findByRole("alert")).toHaveTextContent(/Cache analytics are unavailable: cache offline/)
    await user.click(screen.getByRole("button", { name: "Retry" }))
    for (const text of ["No stored cache entries yet", "Entries live in the account-shared cache"]) {
      expect(await screen.findByText(text)).toBeInTheDocument()
    }
    expect(screen.getByText(/Change Cache scope to Project only or Shared read, private write in General → Caching/)).toBeInTheDocument()
    expect(screen.getByRole("link", { name: "Open General → Caching" })).toHaveAttribute("href", `/p/${PROJECT_ALPHA_ID}/settings?tab=caching`)
    expect(screen.getByRole("button", { name: "Sweep expired" })).toBeDisabled()
    expect(screen.getByRole("button", { name: "Clear cache" })).toBeDisabled()
    view.rerender(<WiredSection canReadCache />)
    expect(screen.getByText("Ask a project admin to change Cache scope in General → Caching to inspect entries per project")).toBeInTheDocument()
    expect(screen.queryByRole("link", { name: "Open General → Caching" })).toBeNull()
    expect(stub.requests.filter((req) => req.url.includes("/cache/metrics")).map((req) => req.url)).toEqual([
      `/api/v1/projects/${PROJECT_ALPHA_ID}/cache/metrics?window=24h`,
      `/api/v1/projects/${PROJECT_ALPHA_ID}/cache/metrics?window=24h`,
    ])
    expect(consoleError).not.toHaveBeenCalled()
  })

  it("isolates members to read-only analytics and entries without write controls and skips reads without settings.read", async () => {
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {})
    const stub = installFetchStub((req) => (req.url.includes("/cache/entries") ? ok({ items: [entryFixture()], total: 1 }) : ok(metricsFixture())))
    const view = render(<WiredSection canReadCache />)
    const volatility = await screen.findByRole("table", { name: "Cache volatility categories" })
    expect(within(volatility).getByText("Semi-static")).toBeInTheDocument()
    expect(within(volatility).getByText("1h")).toBeInTheDocument()
    expect(within(volatility).getByText("Bypassed")).toBeInTheDocument()
    expect(screen.getByText("Stored entries and hit rate by freshness sensitivity, 2.0 KB of 512.0 MB used")).toBeInTheDocument()
    expect(await screen.findByRole("table", { name: "Cached entries" })).toBeInTheDocument()
    expect(screen.queryByRole("button", { name: /clear|purge|delete|pin|unpin|sweep/i })).toBeNull()
    expect(screen.getByRole("combobox", { name: "Pinned" })).toBeInTheDocument()
    const requestCount = stub.requests.length
    view.rerender(<WiredSection canReadCache={false} />)
    expect(screen.getByText("Cache analytics unavailable")).toBeInTheDocument()
    expect(stub.requests).toHaveLength(requestCount)
    expect(consoleError).not.toHaveBeenCalled()
  })

  it("disambiguates duplicate entries with readable attributes, debounces search, and paginates", async () => {
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {})
    const user = userEvent.setup()
    const prefix = "https://docs.example.com/reference/caching/guide/"
    const dupes = [
      entryFixture({ entry_id: "aaaa1111bbbb2222", pinned: true, hit_count: 7, cached_limit: 5 }),
      entryFixture({ entry_id: "cccc3333dddd4444", pinned: false, hit_count: 2, cached_limit: 10, payload_bytes: 4096, age_seconds: 600, expires_at: "2026-12-13T10:05:00Z" }),
      entryFixture({ entry_id: "iiii9999jjjj0000", label: "shared limit query", cached_limit: 10, payload_bytes: 2048, expires_at: "2026-12-13T14:00:00Z" }),
      entryFixture({ entry_id: "kkkk1111llll2222", label: "shared limit query", cached_limit: 10, payload_bytes: 6144, expires_at: "2026-12-13T14:00:00Z" }),
      entryFixture({ entry_id: "mmmm3333nnnn4444", label: "identical meta query", cached_limit: 10, payload_bytes: 2048, hit_count: 3, expires_at: "2026-12-13T14:00:00Z" }),
      entryFixture({ entry_id: "oooo5555pppp6666", label: "identical meta query", cached_limit: 10, payload_bytes: 2048, hit_count: 3, expires_at: "2026-12-13T14:00:00Z" }),
      entryFixture({ entry_id: "eeee5555ffff6666", kind: "fetch", provider: "exa", category: "evergreen", label: `${prefix}alpha`, max_chars: 4000, expires_at: "2026-12-13T12:00:00Z" }),
      entryFixture({ entry_id: "gggg7777hhhh8888", kind: "fetch", provider: "exa", category: "evergreen", label: `${prefix}beta`, max_chars: 8000, expires_at: "2026-12-13T13:00:00Z" }),
    ]
    const stub = installFetchStub((req) => (req.url.includes("/cache/metrics") ? ok(metricsFixture()) : req.url.includes("query_filter=nomatch") ? ok({ items: [], total: 0 }) : ok({ items: dupes, total: 30 })))
    render(<WiredSection canReadCache canWriteCache />)

    const table = await screen.findByRole("table", { name: "Cached entries" })
    expect(within(table).getByText("Limit 5")).toHaveAttribute("title", "Entry key: aaaa1111bbbb")
    expect(within(table).getByText("Limit 10")).toHaveAttribute("title", "Entry key: cccc3333dddd")
    expect(within(table).queryByText(/^Key /)).toBeNull()
    expect(within(table).getByText("Pinned")).toBeInTheDocument()
    expect(within(table).getByText("58m left")).toBeInTheDocument()
    expect(within(table).getByText("Expired")).toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Unpin python asyncio (Tavily, Search, Limit 5)" })).toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Pin python asyncio (Tavily, Search, Limit 10)" })).toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Pin shared limit query (Tavily, Search, 2.0 KB)" })).toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Pin shared limit query (Tavily, Search, 6.0 KB)" })).toBeInTheDocument()
    expect(within(table).getByText("Variant 1")).toHaveAttribute("title", "Entry key: mmmm3333nnnn")
    expect(within(table).getByText("Variant 2")).toHaveAttribute("title", "Entry key: oooo5555pppp")
    expect(within(table).queryByText(/^TTL /)).toBeNull()
    expect(screen.getByRole("button", { name: "Pin identical meta query (Tavily, Search, Variant 1)" })).toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Pin identical meta query (Tavily, Search, Variant 2)" })).toBeInTheDocument()
    expect(screen.getByRole("button", { name: /Pin https:\/\/docs\.example\.com\/.*key eeee5555\)/ })).toBeInTheDocument()
    expect(screen.getByRole("button", { name: /Pin https:\/\/docs\.example\.com\/.*key gggg7777\)/ })).toBeInTheDocument()
    expect(screen.getByText("Showing 1–8 of 30 entries")).toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "Next" }))
    expect(await screen.findByText("Showing 26–30 of 30 entries")).toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Previous" }))
    expect(await screen.findByText("Showing 1–8 of 30 entries")).toBeInTheDocument()

    await pickOption(user, "Operation", "Fetch")
    await pickOption(user, "Category", "Evergreen")
    await pickOption(user, "Pinned", "Pinned only")
    const searchInput = screen.getByLabelText("Filter cached entries by query or URL")
    expect(searchInput).toHaveAttribute("maxLength", "500")
    await user.type(searchInput, "nomatch")
    expect(await screen.findByText("No entries match these filters")).toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Clear filters" }))
    expect(await screen.findByText("Limit 5")).toBeInTheDocument()

    const entryUrls = stub.requests.filter((r) => r.url.includes("/cache/entries")).map((r) => r.url)
    expect(entryUrls.some((u) => u.includes("offset=25"))).toBe(true)
    expect(entryUrls.some((u) => u.includes("kind=fetch") && u.includes("category=evergreen") && u.includes("pinned_only=true") && u.includes("query_filter=nomatch"))).toBe(true)
    expect(consoleError).not.toHaveBeenCalled()
  })

  it("confirms single-entry delete, sweeps expired/evicted, and preserves filters across cache and volatility clears", async () => {
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {})
    const user = userEvent.setup()
    let pinned = false
    const stub = installFetchStub((req) => {
      if (req.url.includes("/cache/metrics")) return ok(metricsFixture())
      if (req.method === "GET" && req.url.includes("/cache/entries")) return ok({ items: [entryFixture({ entry_id: "e1", pinned })], total: 1 })
      if (req.method === "PATCH") { pinned = Boolean((req.body as { pinned?: boolean })?.pinned); return ok({ entry_id: "e1", pinned }) }
      if (req.method === "DELETE" && req.url.includes("/entries/")) return ok({ entry_id: "e1", deleted: true })
      if (req.method === "POST" && req.url.includes("/cleanup")) return ok(cleanupPayload(0, 2, 1))
      return ok(cleanupPayload(5, 0))
    })
    render(<WiredSection canReadCache canWriteCache />)
    await screen.findByRole("table", { name: "Cached entries" })
    expect(screen.queryByRole("button", { name: "Clear Realtime entries" })).toBeNull()

    await user.click(screen.getByRole("button", { name: "Pin python asyncio (Tavily, Search)" }))
    expect(await screen.findByText("Entry pinned")).toBeInTheDocument()
    expect(await screen.findByRole("button", { name: "Unpin python asyncio (Tavily, Search)" })).toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "Delete python asyncio (Tavily, Search)" }))
    await user.click(within(await screen.findByRole("dialog", { name: "Delete cached entry?" })).getByRole("button", { name: "Cancel" }))
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull())
    expect(stub.requests.some((r) => r.method === "DELETE" && r.url.includes("/entries/"))).toBe(false)

    await user.click(screen.getByRole("button", { name: "Delete python asyncio (Tavily, Search)" }))
    await user.click(within(await screen.findByRole("dialog", { name: "Delete cached entry?" })).getByRole("button", { name: "Delete entry" }))
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull())
    expect(await screen.findByText("Entry deleted")).toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "Sweep expired" }))
    expect(await screen.findByText("Removed 3 expired or evicted entries")).toBeInTheDocument()
    await pickOption(user, "Operation", "Search")
    await screen.findByRole("table", { name: "Cached entries" })

    await user.click(screen.getByRole("button", { name: "Clear cache" }))
    const clearDialog = await screen.findByRole("dialog", { name: "Clear project cache?" })
    await user.click(within(clearDialog).getByRole("checkbox", { name: /^Include pinned entries/ }))
    await user.click(within(clearDialog).getByRole("button", { name: "Clear cache" }))
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull())
    expect(await screen.findByText("Cleared 5 cached entries")).toBeInTheDocument()
    expect(screen.getByRole("combobox", { name: "Operation" })).toHaveTextContent("Search")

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

  it("recovers from entries load, write, and purge errors and guards concurrent mutations", async () => {
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {})
    const user = userEvent.setup()
    let failEntries = true, failPin = true, failPurge = true
    let pinGate: ReturnType<typeof deferred<Response>> | null = null, purgeGate: ReturnType<typeof deferred<Response>> | null = null
    const stub = installFetchStub((req) => {
      if (req.url.includes("/cache/metrics")) return ok(metricsFixture())
      if (req.method === "GET" && req.url.includes("/cache/entries")) return failEntries ? (failEntries = false, err(503, { detail: "entries down" })) : ok({ items: [entryFixture({ entry_id: "e1" })], total: 1 })
      if (req.method === "PATCH") return failPin ? (failPin = false, err(500, { detail: "pin failed" })) : (pinGate ? pinGate.promise : ok({ entry_id: "e1", pinned: true }))
      return failPurge ? (failPurge = false, err(500, { detail: "purge failed" })) : (purgeGate ? purgeGate.promise : ok(cleanupPayload(1, 0)))
    })
    render(<WiredSection canReadCache canWriteCache />)
    expect(await screen.findByRole("alert")).toHaveTextContent(/Cached entries are unavailable/)
    await user.click(screen.getByRole("button", { name: "Retry" }))
    await screen.findByRole("table", { name: "Cached entries" })

    const pinBtn = screen.getByRole("button", { name: "Pin python asyncio (Tavily, Search)" })
    await user.click(pinBtn)
    expect(await screen.findByRole("alert")).toHaveTextContent(/pin failed/)

    pinGate = deferred<Response>()
    fireEvent.click(pinBtn); fireEvent.click(pinBtn)
    await waitFor(() => expect(screen.getByRole("button", { name: "Sweep expired" })).toBeDisabled())
    expect(screen.getByRole("button", { name: "Clear cache" })).toBeDisabled()
    expect(stub.requests.filter((r) => r.method === "PATCH")).toHaveLength(2)
    pinGate.resolve(ok({ entry_id: "e1", pinned: true }))
    expect(await screen.findByText("Entry pinned")).toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "Clear cache" }))
    const errDlg = await screen.findByRole("dialog", { name: "Clear project cache?" })
    await user.click(within(errDlg).getByRole("button", { name: "Clear cache" }))
    expect(await within(errDlg).findByRole("alert")).toHaveTextContent(/purge failed/)
    await user.click(within(errDlg).getByRole("button", { name: "Cancel" }))
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull())

    purgeGate = deferred<Response>()
    await user.click(screen.getByRole("button", { name: "Clear cache" }))
    const busyDlg = await screen.findByRole("dialog", { name: "Clear project cache?" })
    const confirmBtn = within(busyDlg).getByRole("button", { name: "Clear cache" })
    fireEvent.click(confirmBtn); fireEvent.click(confirmBtn)
    await waitFor(() => expect(within(busyDlg).getByRole("checkbox", { name: /^Include pinned entries/ })).toBeDisabled())
    expect(stub.requests.filter((r) => r.method === "DELETE")).toHaveLength(2)
    purgeGate.resolve(ok(cleanupPayload(1, 0)))
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull())
    expect(await screen.findByText("Cleared 1 cached entry")).toBeInTheDocument()
    expect(consoleError).not.toHaveBeenCalled()
  })

  it("steps back from page 2 on pinned unpin or entry delete and recovers from past-the-end pages", async () => {
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {})
    const user = userEvent.setup()
    let stalePage2 = false
    const stub = installFetchStub((req) => {
      if (req.url.includes("/cache/metrics")) return ok(metricsFixture())
      if (req.method === "PATCH") return ok({ entry_id: "p2", pinned: false })
      if (req.method === "DELETE") return ok({ entry_id: "p2", deleted: true })
      const offset = Number(new URL(req.url, "http://localhost").searchParams.get("offset") ?? "0")
      if (offset === 25) return ok(stalePage2 ? { items: [], total: 10 } : { items: [entryFixture({ entry_id: "p2", label: "page two entry", pinned: true })], total: 26 })
      return ok({ items: [entryFixture({ entry_id: "p1", label: "page one entry", pinned: true })], total: 26 })
    })
    render(<WiredSection canReadCache canWriteCache />)
    expect(await screen.findByText("page one entry")).toBeInTheDocument()
    await pickOption(user, "Pinned", "Pinned only")
    await waitFor(() => expect(stub.requests.some((r) => r.url.includes("pinned_only=true"))).toBe(true))
    expect(await screen.findByText("page one entry")).toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "Next" }))
    expect(await screen.findByText("page two entry")).toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Unpin page two entry (Tavily, Search)" }))
    expect(await screen.findByText("page one entry")).toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "Next" }))
    expect(await screen.findByText("page two entry")).toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Delete page two entry (Tavily, Search)" }))
    await user.click(within(await screen.findByRole("dialog", { name: "Delete cached entry?" })).getByRole("button", { name: "Delete entry" }))
    expect(await screen.findByText("page one entry")).toBeInTheDocument()

    stalePage2 = true
    await user.click(screen.getByRole("button", { name: "Next" }))
    expect(await screen.findByText("No entries on this page")).toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Previous page" }))
    expect(await screen.findByText("page one entry")).toBeInTheDocument()
    expect(consoleError).not.toHaveBeenCalled()
  })
})
