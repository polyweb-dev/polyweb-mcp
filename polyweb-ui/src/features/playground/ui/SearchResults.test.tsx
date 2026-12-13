import { beforeEach, describe, expect, it, vi } from "vitest"
import { render, screen, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { SearchResults } from "./SearchResults"
import type { SearchResponse } from "@/domains/execution"
import { mapSearchResponse } from "@/services/api/mappers"
import { searchResponseFixture } from "@/test/backendFixtures"
import type { TraceDetailsRequest } from "../model/traceDetailsSlot"

const prices = vi.hoisted(() => vi.fn())
vi.mock("@/domains/providers", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/domains/providers")>(),
  getProviderPrices: prices,
}))
beforeEach(() => {
  prices.mockReset().mockImplementation(() => new Promise(() => {}))
  renderTraceDetails.mockClear()
})

const renderTraceDetails = vi.fn((request: TraceDetailsRequest) => (
  <div role="dialog" aria-label="Trace detail">
    <span>trace {request.traceId ?? `none (${request.reason})`}</span>
    <button type="button" onClick={request.onClose}>Close</button>
  </div>
))

function controller() {
  return {
    selectedResultForPreview: null,
    setSelectedResultForPreview: vi.fn(),
    copied: false,
    copyToClipboard: vi.fn(),
    isSearching: false,
    isFetching: false,
    canFetch: true,
    handleFetchResult: vi.fn(() => Promise.resolve()),
  }
}

function result(providerId: string): SearchResponse {
  return {
    query: "hello",
    results: [
      {
        id: providerId + "-0",
        providerId,
        providerName: providerId,
        title: "Result one",
        url: "https://example.com/one",
        snippet: "Snippet one.",
        relevanceScore: 0.9,
      },
    ],
    totalResults: 1,
    selectedProviderId: providerId,
    fallbackChain: [providerId],
    waterfall: [],
    executionTimeMs: 187,
    costEstimateCredits: 7,
    timestamp: "2026-09-06T10:02:00Z",
  }
}

function cardFor(title: RegExp): HTMLElement {
  const article = screen.getByRole("button", { name: title }).closest("article")
  if (article === null) throw new Error(`Expected <article> ancestor for ${String(title)}`)
  return article
}

describe("SearchResults usage label", () => {
  it("shows per-result attribution only when the response contains multiple providers", () => {
    const search = result("tavily")
    const { rerender } = render(<SearchResults controller={controller() as never} renderTraceDetails={renderTraceDetails} result={search} />)
    expect(within(cardFor(/^Result one/)).queryByText("Tavily")).toBeNull()
    rerender(<SearchResults controller={controller() as never} renderTraceDetails={renderTraceDetails} result={{ ...search,
      results: [...search.results, { ...search.results[0]!, id: "brave-0", title: "Result two", providerId: "brave" }],
    }} />)
    expect(within(cardFor(/^Result one/)).getByText("Tavily")).toBeInTheDocument()
    expect(within(cardFor(/^Result two/)).getByText("Brave Search")).toBeInTheDocument()
  })
  it("shows an unknown cost when no unit kind is recorded", () => {
    render(<SearchResults controller={controller() as never} renderTraceDetails={renderTraceDetails} result={result("tavily")} />)
    expect(screen.getByText("Cost")).toBeInTheDocument()
    expect(screen.getByText("—")).toBeInTheDocument()
    expect(screen.queryByText("Credits")).toBeNull()
    expect(screen.queryByText("Units")).toBeNull()
  })

  it("does not present native provider credits as dollars", () => {
    render(<SearchResults controller={controller() as never} renderTraceDetails={renderTraceDetails} result={{ ...result("tavily"), costUnitKind: "CREDIT" }} />)
    expect(screen.getByText("—")).toBeInTheDocument()
    expect(screen.queryByText("Credits")).toBeNull()
  })

  it("formats a recorded dollar cost per call", () => {
    render(
      <SearchResults
        controller={controller() as never}
        renderTraceDetails={renderTraceDetails}
        result={{ ...result("exa"), costEstimateCredits: 0.007, costUnitKind: "USD" }}
      />
    )
    expect(screen.getByText("Cost")).toBeInTheDocument()
    expect(screen.getByText("$0.0070")).toBeInTheDocument()
    expect(screen.queryByText("Units")).toBeNull()
  })

  it("names a keyless call Free instead of a zero amount", () => {
    render(
      <SearchResults
        controller={controller() as never}
        renderTraceDetails={renderTraceDetails}
        result={{ ...result("keenable"), costEstimateCredits: 0, costUnitKind: "FREE" }}
      />
    )
    expect(screen.getByText("Free")).not.toBeNull()
  })

  it("shows a recorded zero dollar charge as free", () => {
    render(<SearchResults controller={controller() as never} renderTraceDetails={renderTraceDetails} result={{ ...result("exa"), costEstimateCredits: 0, costUnitKind: "USD" }} />)
    expect(screen.getByText("Free")).toBeInTheDocument()
  })

  it("uses the catalog price when the call did not record dollars", async () => {
    prices.mockResolvedValue([{ providerType: "tavily", free: false, callCostUsd: { search: "0.008" } }])
    render(<SearchResults controller={controller() as never} renderTraceDetails={renderTraceDetails} result={result("tavily")} />)
    expect(await screen.findByText("$0.0080")).toBeInTheDocument()
  })

  it("uses Free for a free catalog provider without recorded dollars", async () => {
    prices.mockResolvedValue([{ providerType: "keenable", free: true, callCostUsd: {} }])
    render(<SearchResults controller={controller() as never} renderTraceDetails={renderTraceDetails} result={result("keenable")} />)
    expect(await screen.findByText("Free")).toBeInTheDocument()
  })

  it("uses a shared View details button and no list-level selection hint", () => {
    render(<SearchResults controller={controller() as never} renderTraceDetails={renderTraceDetails} result={result("brave")} />)
    const button = screen.getByRole("button", { name: "View details" })
    expect(button).toHaveAttribute("data-slot", "button")
    expect(button).toHaveAttribute("aria-haspopup", "dialog")
    expect(screen.queryByRole("button", { name: /raw JSON/i })).toBeNull()
    expect(screen.queryByRole("group", { name: "Raw search response" })).toBeNull()
    expect(screen.queryByText("Select item to inspect")).toBeNull()
  })
})

describe("SearchResults View details", () => {
  const TRACE_ID = "a".repeat(32)

  it("opens the trace inspector for the call's trace id and closes it", async () => {
    const user = userEvent.setup()
    render(<SearchResults controller={controller() as never} renderTraceDetails={renderTraceDetails} result={{ ...result("brave"), traceId: TRACE_ID }} />)
    expect(renderTraceDetails).not.toHaveBeenCalled()

    await user.click(screen.getByRole("button", { name: "View details" }))
    expect(within(screen.getByRole("dialog", { name: "Trace detail" })).getByText(`trace ${TRACE_ID}`)).toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "Close" }))
    expect(screen.queryByRole("dialog", { name: "Trace detail" })).toBeNull()
    expect(screen.getByText("Result one")).toBeInTheDocument()
  })

  it.each([
    ["absent (saved before trace links)", undefined, "not_saved"],
    ["null (no X-Trace-Id)", null, "not_recorded"],
    ["empty", "", "not_recorded"],
    ["not a string", 42 as unknown as string, "not_recorded"],
  ])("hands the inspector no trace id when the stored id is %s", async (_label, traceId, reason) => {
    const user = userEvent.setup()
    render(<SearchResults controller={controller() as never} renderTraceDetails={renderTraceDetails} result={{ ...result("brave"), traceId }} />)
    await user.click(screen.getByRole("button", { name: "View details" }))
    expect(screen.getByText(`trace none (${reason})`)).toBeInTheDocument()
  })

  // Review B1: a search that was still running lands while the popup is open.
  it("keeps the opened trace when newer results replace the list underneath", async () => {
    const user = userEvent.setup()
    const NEWER_TRACE_ID = "b".repeat(32)
    const { rerender } = render(
      <SearchResults controller={controller() as never} renderTraceDetails={renderTraceDetails} result={{ ...result("brave"), traceId: TRACE_ID }} />
    )
    await user.click(screen.getByRole("button", { name: "View details" }))

    rerender(
      <SearchResults controller={controller() as never} renderTraceDetails={renderTraceDetails} result={{ ...result("exa"), traceId: NEWER_TRACE_ID }} />
    )

    const dialog = screen.getByRole("dialog", { name: "Trace detail" })
    expect(within(dialog).getByText(`trace ${TRACE_ID}`)).toBeInTheDocument()
    expect(within(dialog).queryByText(`trace ${NEWER_TRACE_ID}`)).toBeNull()

    await user.click(screen.getByRole("button", { name: "Close" }))
    await user.click(screen.getByRole("button", { name: "View details" }))
    expect(screen.getByText(`trace ${NEWER_TRACE_ID}`)).toBeInTheDocument()
  })

  it("shows unambiguous Saved signal, Originally from, no homogeneous card badges, and snippet-first inspector on cache hits", () => {
    const cachedItem = {
      ...result("brave").results[0]!,
      cache: { cached: true, tier: "hybrid" as const, ageSeconds: 120, category: "semi_static" as const, similarity: 0.95, matchedQuery: "python async search" },
    }
    const cachedSearch: SearchResponse = {
      ...result("brave"),
      executionTimeMs: 14,
      costEstimateCredits: 0,
      costUnitKind: "FREE",
      results: [cachedItem, { ...cachedItem, id: "brave-1", title: "Result two" }],
      cache: {
        cached: true, tier: "hybrid", ageSeconds: 120, ttlSeconds: 300, ttlRemainingSeconds: 180,
        category: "semi_static", similarity: 0.95, cachedItemCount: 2, liveItemCount: 0, estimatedSavingsUsd: 0.005,
      },
    }
    const { container } = render(
      <SearchResults
        controller={{ ...controller(), selectedResultForPreview: cachedItem } as never}
        renderTraceDetails={renderTraceDetails}
        result={cachedSearch}
      />
    )
    expect(screen.getByText("$0.0050")).toBeInTheDocument()
    expect(screen.queryByText("Cost")).toBeNull()
    expect(screen.queryByText("Free")).toBeNull()
    expect(screen.getAllByText("Originally from").length).toBeGreaterThanOrEqual(1)
    expect(screen.queryByText("Resolved by")).toBeNull()
    const sourceValue = screen.getByText("Hybrid 95%")
    expect(sourceValue).toHaveClass("font-medium", "text-[var(--accent-seafoam)]")
    expect(sourceValue).not.toHaveClass("border")
    expect(sourceValue).not.toHaveClass("text-[11px]")
    expect(within(cardFor(/^Result one/)).queryByText(/Hybrid|Cached/)).toBeNull()
    const html = container.innerHTML
    expect(html.indexOf("Snippet summary")).toBeLessThan(html.indexOf("TTL left"))
    expect(screen.getByText("Semi-static")).toBeInTheDocument()
    expect(screen.queryByText("semi_static")).toBeNull()
    expect(screen.getByText("Matched query").closest("dl")).not.toBeNull()
    expect(screen.getByText("python async search").closest("dl")).not.toBeNull()
    const inspector = screen.getByRole("region", { name: "Result inspector and execution waterfall" })
    expect(within(inspector).queryByText("Source")).toBeNull()
    expect(within(inspector).queryByText("Age")).toBeNull()
  })

  it("renders per-card cache badges only when results mix cached and live sources", () => {
    const base = result("brave")
    const cachedHit = { ...base.results[0]!, id: "r1", title: "Cached hit", cache: { cached: true, tier: "exact" as const, similarity: Number.NaN } }
    const mixed: SearchResponse = {
      ...base,
      results: [cachedHit, { ...base.results[0]!, id: "r2", title: "Live hit", cache: { cached: false } }],
      cache: { cached: true, tier: "hybrid", similarity: 1.5, matchedQuery: "leaked query", ttlRemainingSeconds: 180, cachedItemCount: 1, liveItemCount: 1 },
    }
    render(<SearchResults controller={{ ...controller(), selectedResultForPreview: cachedHit } as never} renderTraceDetails={renderTraceDetails} result={mixed} />)
    const cardExactBadge = within(cardFor(/^Cached hit/)).getByText("Exact")
    expect(cardExactBadge).toHaveClass("border", "text-[11px]")
    const cardLiveBadge = within(cardFor(/^Live hit/)).getByText("Live")
    expect(cardLiveBadge).toHaveClass("border", "text-[11px]")
    expect(screen.queryByText("leaked query")).toBeNull()
    expect(screen.queryByText("TTL left")).toBeNull()
    expect(screen.queryByText(/NaN%|150%/)).toBeNull()
  })

  it("shows Intent routing indicator in the stats strip when provider_metadata.intent_routing is returned and omits it when absent", () => {
    const plain = mapSearchResponse(searchResponseFixture({ provider: "serper" }) as never, {
      wallClockMs: 120,
      catalogNameOf: () => "Serper",
    })
    const { rerender } = render(
      <SearchResults controller={controller() as never} renderTraceDetails={renderTraceDetails} result={plain} />
    )
    expect(screen.queryByText("Intent")).toBeNull()

    const routed = mapSearchResponse(
      {
        ...searchResponseFixture({ provider: "serper" }),
        provider_metadata: {
          search_type: "news",
          intent_routing: {
            enabled: true,
            selected_search_type: "news",
            confidence: 0.95,
            model: "typesafe/jev-1.14",
            latency_ms: 12.2,
            fallback_reason: null,
          },
        },
      } as never,
      { wallClockMs: 120, catalogNameOf: () => "Serper" }
    )
    rerender(
      <SearchResults controller={controller() as never} renderTraceDetails={renderTraceDetails} result={routed} />
    )
    expect(screen.getByText("Intent")).toBeInTheDocument()
    const routedValue = screen.getByText("News · 95%")
    expect(routedValue).toHaveAttribute("title", "typesafe/jev-1.14 · 12 ms")

    const fallback = mapSearchResponse(
      {
        ...searchResponseFixture({ provider: "serper" }),
        provider_metadata: {
          search_type: "search",
          intent_routing: {
            enabled: true,
            selected_search_type: "search",
            confidence: 0.42,
            model: "typesafe/jev-1.14",
            latency_ms: 18.4,
            fallback_reason: "low_confidence",
          },
        },
      } as never,
      { wallClockMs: 120, catalogNameOf: () => "Serper" }
    )
    rerender(
      <SearchResults controller={controller() as never} renderTraceDetails={renderTraceDetails} result={fallback} />
    )
    const fallbackValue = screen.getByText("Search (fallback)")
    expect(fallbackValue).toHaveAttribute("title", "typesafe/jev-1.14 · 18 ms · fallback: low_confidence")
  })
})
