import { afterEach, describe, expect, it, vi } from "vitest"
import { fireEvent, render, screen, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { err, installFetchStub, ok } from "@/test/fetchMock"
import { PROJECT_ALPHA_ID } from "@/test/accessFixtures"
import { ProjectCacheTab } from "./ProjectCacheTab"

function metricsFixture(overrides: Record<string, unknown> = {}) {
  return {
    window_hours: 24,
    total_lookups: 20,
    total_hits: 15,
    total_misses: 5,
    total_bypasses: 1,
    hit_rate: 0.76,
    hits_by_tier: { exact: 10, hybrid: 5 },
    estimated_savings_usd: "0.05",
    quota_calls_avoided: 15,
    avg_hit_latency_ms: 12,
    avg_miss_latency_ms: 210,
    speedup_factor: 17.5,
    storage_entries: 42,
    storage_bytes: 2048,
    max_cache_bytes: 536_870_912,
    head_hit_share: 0.68,
    one_hit_tail_ratio: 0.24,
    categories: [
      { category: "semi_static", entries: 12, pinned_entries: 2, payload_bytes: 1024, hits: 9, misses: 3, hit_rate: 0.75, avg_ttl_seconds: 3600 },
      { category: "realtime", entries: 0, pinned_entries: 0, payload_bytes: 0, hits: 0, misses: 2, hit_rate: 0, avg_ttl_seconds: 0 },
    ],
    timeline: [
      { bucket_start: "2026-12-13T10:00:00Z", exact_hits: 12, semantic_hits: 0, bm25_hits: 0, hybrid_hits: 0, url_hits: 0, misses: 3, bypasses: 0, hit_rate: 0.8, savings_usd: "0.04" },
      { bucket_start: "2026-12-13T11:00:00Z", exact_hits: 3, semantic_hits: 0, bm25_hits: 0, hybrid_hits: 0, url_hits: 0, misses: 2, bypasses: 0, hit_rate: 0.6, savings_usd: "0.01" },
    ],
    active_backend: "sqlite",
    active_retrieval_mode: "exact_only",
    generated_at: "2026-12-13T11:05:00Z",
    ...overrides,
  }
}

describe("ProjectCacheTab", () => {
  afterEach(() => {
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
  })

  it("renders KPIs, interactive timeline readout, ranked tiers without progressbar roles, volatility table, and window reload", async () => {
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {})
    const user = userEvent.setup()
    let calls = 0
    const stub = installFetchStub(() => {
      calls += 1
      return ok(metricsFixture({ hit_rate: calls === 1 ? 0.76 : calls === 2 ? 0.78 : 0.82 }))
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

    expect(stub.requests.map((req) => req.url)).toEqual([
      `/api/v1/projects/${PROJECT_ALPHA_ID}/cache/metrics?window_hours=24`,
      `/api/v1/projects/${PROJECT_ALPHA_ID}/cache/metrics?window_hours=168`,
      `/api/v1/projects/${PROJECT_ALPHA_ID}/cache/metrics?window_hours=168`,
    ])
    expect(consoleError).not.toHaveBeenCalled()
  })

  it("handles empty timeline, single-bucket timeline, and retryable errors cleanly", async () => {
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {})
    const user = userEvent.setup()
    let calls = 0
    installFetchStub(() => {
      calls += 1
      if (calls === 1) return err(503, { detail: "cache offline" })
      if (calls === 2) return ok(metricsFixture({ total_lookups: 0, total_hits: 0, total_misses: 0, hit_rate: 0, speedup_factor: null, categories: [], timeline: [] }))
      return ok(metricsFixture({
        total_lookups: 5, total_hits: 4, total_misses: 1, hit_rate: 0.8,
        timeline: [{ bucket_start: "2026-12-13T10:00:00Z", exact_hits: 4, misses: 1, savings_usd: "0.02" }],
      }))
    })

    render(<ProjectCacheTab accountId="acc-1" projectId={PROJECT_ALPHA_ID} canReadCache />)

    expect(await screen.findByRole("alert")).toHaveTextContent(/Cache analytics are unavailable/)
    await user.click(screen.getByRole("button", { name: "Retry" }))
    expect(await screen.findByText("No cache lookups in this window")).toBeInTheDocument()
    expect(screen.getByText("No stored cache entries yet")).toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "Refresh" }))
    expect(await screen.findByRole("button", { name: /4 cached, 1 live \(80\.0%, \$0\.02 saved\)/ })).toBeInTheDocument()
    expect(consoleError).not.toHaveBeenCalled()
  })

  it("renders read-only analytics without write controls and skips reads without settings.read", async () => {
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {})
    const stub = installFetchStub(() => ok(metricsFixture()))

    const view = render(<ProjectCacheTab accountId="acc-1" projectId={PROJECT_ALPHA_ID} canReadCache />)
    expect(await screen.findByText("76.0%")).toBeInTheDocument()
    expect(screen.queryByRole("button", { name: /clear|purge|delete|pin/i })).toBeNull()

    view.rerender(<ProjectCacheTab accountId="acc-1" projectId={PROJECT_ALPHA_ID} canReadCache={false} />)
    expect(screen.getByText("Cache analytics unavailable")).toBeInTheDocument()
    expect(stub.requests).toHaveLength(1)
    expect(consoleError).not.toHaveBeenCalled()
  })
})
