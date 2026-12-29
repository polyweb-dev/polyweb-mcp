import { describe, expect, it, vi } from "vitest"
import { render, screen, within } from "@testing-library/react"
import { deriveProviderAttempts, mapTraceDetail } from "@/domains/activity"
import { aggregatedTraceDetailFixture, traceDetailFixture } from "@/test/fixtures/activity"
import { TraceDetailSummary } from "./TraceDetailSummary"

/**
 * TASK-000063 summary-rail attribution: the detail rail carries its own
 * Initiated by cell, so the dialog attribution is covered even when the
 * dialog test targets another scenario.
 */
describe("TraceDetailSummary actor identity", () => {
  function railValues(rail: HTMLElement): (string | null)[] {
    return Array.from(rail.querySelectorAll(":scope > div dd")).map((value) => value.textContent)
  }

  it("renders the attribution rail cell with the display name only, beside the provider", () => {
    const trace = mapTraceDetail(
      traceDetailFixture({
        actor_type: "human",
        first_name: "Ada",
        last_name: "Lovelace",
        username: "ada",
        // An older backend may still send an email; it must never be rendered.
        email: "ada@example.com",
      })
    )
    const { container } = render(<TraceDetailSummary trace={trace} attempt={null} />)

    const rail = screen.getByText("Initiated by").closest("dl")!
    expect(
      Array.from(rail.querySelectorAll(":scope > div dt")).map((term) => term.textContent)
    ).toEqual(["Status", "Provider", "Initiated by", "Total latency", "Results"])
    expect(screen.getByText("Ada Lovelace")).toHaveAttribute("title", "Ada Lovelace")
    expect(railValues(rail)[2]).toBe("Ada Lovelace")
    expect(container.innerHTML).not.toContain("ada@example.com")
    expect(screen.getByText("Keenable")).toBeInTheDocument()
  })

  it("shows the username, else Unknown user, and never an email", () => {
    const named = mapTraceDetail(
      traceDetailFixture({ actor_type: "human", username: "ada", email: "ada@example.com" })
    )
    const { container, unmount } = render(<TraceDetailSummary trace={named} attempt={null} />)
    expect(railValues(screen.getByText("Initiated by").closest("dl")!)[2]).toBe("ada")
    expect(container.innerHTML).not.toContain("ada@example.com")
    unmount()

    const unnamed = mapTraceDetail(
      traceDetailFixture({ actor_type: "human", email: "ghost@example.com" })
    )
    const second = render(<TraceDetailSummary trace={unnamed} attempt={null} />)
    expect(railValues(screen.getByText("Initiated by").closest("dl")!)[2]).toBe("Unknown user")
    expect(second.container.innerHTML).not.toContain("ghost@example.com")
  })

  it("shows You for nameless self, keeps named self unchanged, and shows Unknown user for nameless other", () => {
    const SELF_ID = "11111111-1111-4111-8111-111111111111"
    const OTHER_ID = "22222222-2222-4222-8222-222222222222"

    const namelessSelf = mapTraceDetail(
      traceDetailFixture({ actor_type: "human", user_id: SELF_ID, email: "self@example.com" })
    )
    const first = render(<TraceDetailSummary trace={namelessSelf} attempt={null} accountId={SELF_ID} />)
    expect(railValues(screen.getByText("Initiated by").closest("dl")!)[2]).toBe("You")
    expect(first.container.innerHTML).not.toContain("self@example.com")
    first.unmount()

    const namedSelf = mapTraceDetail(
      traceDetailFixture({ actor_type: "human", actor_id: SELF_ID, username: "admin1" })
    )
    const second = render(<TraceDetailSummary trace={namedSelf} attempt={null} accountId={SELF_ID} />)
    expect(railValues(screen.getByText("Initiated by").closest("dl")!)[2]).toBe("admin1")
    second.unmount()

    const namelessOther = mapTraceDetail(
      traceDetailFixture({ actor_type: "human", actor_id: OTHER_ID, email: "other@example.com" })
    )
    const third = render(<TraceDetailSummary trace={namelessOther} attempt={null} accountId={SELF_ID} />)
    expect(railValues(screen.getByText("Initiated by").closest("dl")!)[2]).toBe("Unknown user")
    expect(third.container.innerHTML).not.toContain("other@example.com")
  })

  it("shows the API key name with `API key · prefix` beneath it", () => {
    const trace = mapTraceDetail(
      traceDetailFixture({
        actor_type: "project_api_key",
        api_key_name: "test-key",
        api_key_prefix: "pw_live_ab12",
        username: "ada",
        first_name: "Ada",
        last_name: "Lovelace",
        email: "ada@example.com",
      })
    )
    render(<TraceDetailSummary trace={trace} attempt={null} />)

    const rail = screen.getByText("Initiated by").closest("dl")!
    expect(railValues(rail)[2]).toBe("test-keyAPI key · pw_live_ab12")
    expect(screen.getByText("test-key")).toBeInTheDocument()
    expect(screen.getByText("pw_live_ab12")).toHaveClass("font-mono")
    expect(rail?.textContent).not.toContain("Ada Lovelace")
    expect(rail?.textContent).not.toContain("ada@example.com")
  })

  it("falls back to the plain API key label when the key name is null", () => {
    const trace = mapTraceDetail(
      traceDetailFixture({
        actor_type: "project_api_key",
        api_key_name: null,
        api_key_prefix: null,
      })
    )
    render(<TraceDetailSummary trace={trace} attempt={null} />)

    const rail = screen.getByText("Initiated by").closest("dl")!
    expect(railValues(rail)[2]).toBe("API key")
  })

  it("keeps legacy missing payload rows quiet without naming a project", () => {
    const trace = mapTraceDetail(traceDetailFixture())
    render(<TraceDetailSummary trace={trace} attempt={null} />)

    const rail = screen.getByText("Initiated by").closest("dl")!
    expect(rail).toHaveTextContent("—")
    expect(rail?.textContent).not.toContain("Alpha")
  })
})

describe("TraceDetailSummary total latency of an inconsistent root", () => {
  it("shows the span envelope, not 0 ms, when the root duration is smaller than its children", () => {
    const at = (seconds: string) => `2026-10-01T10:00:${seconds}Z`
    const span = (id: string, parent: string | null, name: string, start: string, end: string, ms: number) => ({
      span_id: id.padEnd(16, "0"),
      parent_span_id: parent === null ? null : parent.padEnd(16, "0"),
      name,
      stage: name,
      kind: "internal",
      started_at: at(start),
      ended_at: at(end),
      duration_ms: ms,
      outcome: "success",
      error: null,
      events: [],
    })
    const trace = mapTraceDetail(
      traceDetailFixture({
        operation: "fetch",
        started_at: at("20.568000"),
        duration_ms: 0,
        spans: [
          span("aa", null, "POST /fetch", "20.568000", "19.352000", 0),
          span("bb", "aa", "polyweb.route", "18.888000", "18.922000", 34),
          span("cc", "aa", "polyweb.provider", "18.923000", "19.318000", 394),
          span("ee", "aa", "polyweb.response", "19.352000", "19.352000", 1),
        ],
      })
    )
    render(<TraceDetailSummary trace={trace} attempt={null} />)

    const cell = screen.getByText("Total latency").closest("div")!
    expect(cell).toHaveTextContent("464 ms")
    expect(cell).not.toHaveTextContent(/^Total latency0 ms$/)
  })

  it("integrates cache provenance with hairline dividers on hits and hides category on bypass", () => {
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {})
    try {
      const hit = mapTraceDetail(traceDetailFixture({
        provider: "brave", duration_ms: 8, spans: [], cache_hit_tier: "semantic", cache_savings_usd: "0.0050",
        cache_age_seconds: 120, cache_ttl_remaining_seconds: 1800, cache_category: "semi_static", cache_similarity: 0.94, cache_mode: "auto",
      }))
      const { rerender, container } = render(<TraceDetailSummary trace={hit} attempt={null} />)
      const rail = screen.getByText("Originally from").closest("dl")!
      expect(Array.from(rail.querySelectorAll(":scope > div dt")).map((t) => t.textContent)).toEqual(["Status", "Originally from", "Initiated by", "Total latency", "Results"])
      expect(rail.className).not.toContain("divide-[var(--muted)]")
      expect(screen.getByText("Brave Search").parentElement).toHaveClass("whitespace-nowrap")
      expect(screen.getByText("8 ms")).toHaveClass("text-[var(--accent-seafoam)]")

      const strip = screen.getByLabelText("Cache provenance")
      const source = within(strip).getByText("Semantic")
      expect(source).toHaveClass("text-[var(--accent-seafoam)]")
      expect(source.className).not.toContain("border")
      expect(within(strip).getByText("Est. avoided")).toBeInTheDocument()
      const savedVal = within(strip).getByText("$0.0050")
      expect(savedVal).toHaveClass("text-[var(--accent-seafoam)]")
      expect(savedVal.parentElement).toHaveAttribute("title", expect.stringMatching(/not an actual invoice reduction/i))
      for (const value of ["2m", "30m", "94%", "Semi-static", "Auto"]) expect(within(strip).getByText(value)).toBeInTheDocument()
      expect(container.textContent).not.toMatch(/Cost Free|semi_static/)
      rerender(<TraceDetailSummary trace={mapTraceDetail(traceDetailFixture({ spans: [], cache_hit_tier: "bypass", cache_category: "semi_static", cache_bypass_reason: "cache_mode_live", cache_mode: "live" }))} attempt={null} />)
      expect(screen.getByText("Provider")).toBeInTheDocument()
      const bypassStrip = screen.getByLabelText("Cache provenance")
      expect(within(within(bypassStrip).getByText("Source").parentElement!).getByText("Live")).toHaveAttribute("title", "Bypassed by Live cache mode")
      expect(within(bypassStrip).queryByText("Category")).not.toBeInTheDocument()
      expect(within(bypassStrip).queryByText("Bypass reason")).not.toBeInTheDocument()
      expect(container.textContent).not.toContain("cache_mode_live")
      rerender(<TraceDetailSummary trace={mapTraceDetail(traceDetailFixture({ spans: [], cache_hit_tier: "bypass", cache_bypass_reason: "pii:email", cache_mode: "auto" }))} attempt={null} />)
      expect(within(screen.getByLabelText("Cache provenance")).getByText("Personal data detected")).toBeInTheDocument()
      rerender(<TraceDetailSummary trace={mapTraceDetail(traceDetailFixture({ provider: null, outcome: "error", result_count: null, spans: [], error: { type: "cache_only_miss", message: "cache_only_miss" }, cache_hit_tier: "miss", cache_mode: "cached", cache_bypass_reason: "cache_miss" }))} attempt={null} />)
      const missStrip = screen.getByLabelText("Cache provenance")
      expect(within(missStrip).getByText("Not in cache")).toBeInTheDocument()
      expect(within(missStrip).getByText("Cached")).toBeInTheDocument()
      expect(within(missStrip).queryByText("Live")).not.toBeInTheDocument()
      expect(within(missStrip).queryByText("Bypass reason")).not.toBeInTheDocument()
      expect(container.textContent).not.toContain("cache_only_miss")
      expect(errorSpy).not.toHaveBeenCalled()
    } finally {
      errorSpy.mockRestore()
    }
  })

  it("shows billing status, requested routing, and span-inferred provider in detail summary", () => {
    const unbilled = mapTraceDetail(
      traceDetailFixture({
        provider: null,
        outcome: "error",
        result_count: 0,
        billed: false,
        cost_usd: "0",
        routing: { mode: "require", providers: ["firecrawl"], fallback: false },
        spans: [
          {
            span_id: "aa00000000000001",
            parent_span_id: null,
            name: "polyweb.provider",
            stage: "Provider request",
            kind: "client",
            provider: "firecrawl",
            started_at: "2026-09-29T09:15:00.000000Z",
            ended_at: "2026-09-29T09:15:00.120000Z",
            duration_ms: 120,
            outcome: "error",
            error: { type: "quota_exhausted", message: "Firecrawl quota or credits exhausted (HTTP 402)" },
            events: [],
          },
        ],
      })
    )
    const { rerender } = render(<TraceDetailSummary trace={unbilled} attempt={null} />)
    const rail = screen.getByText("Provider").closest("dl")!
    expect(within(rail).getByText("Firecrawl")).toBeInTheDocument()
    const meta = screen.getByLabelText("Billing and routing")
    const unbilledVal = within(meta).getByText("$0 Unbilled")
    expect(unbilledVal).toBeInTheDocument()
    expect(unbilledVal.className).not.toContain("text-[var(--muted)]")
    expect(within(meta).getByText("Require · Firecrawl")).toBeInTheDocument()
    expect(within(meta).getByText("Disabled")).toBeInTheDocument()

    const uncertain = mapTraceDetail(
      traceDetailFixture({
        provider: "tavily",
        outcome: "error",
        billed: null,
        cost_usd: null,
        routing: { mode: "prefer", providers: ["tavily"], fallback: true },
        spans: [],
      })
    )
    rerender(<TraceDetailSummary trace={uncertain} attempt={null} />)
    const uncertainMeta = screen.getByLabelText("Billing and routing")
    const uncertainVal = within(uncertainMeta).getByText("Billing uncertain")
    expect(uncertainVal).toBeInTheDocument()
    expect(uncertainVal.className).not.toContain("text-[var(--muted)]")
    expect(within(uncertainMeta).getByText("Prefer · Tavily")).toBeInTheDocument()
    expect(within(uncertainMeta).getByText("Allowed")).toBeInTheDocument()
  })
})


/**
 * The strips hold a varying number of facts. Whatever the count, a strip fills
 * its row and every cell draws the same hairlines, so no border can go missing.
 */
describe("TraceDetailSummary strip layout", () => {
  const cacheHit = {
    cache_hit_tier: "url", cache_origin: "local", cache_savings_usd: "0.0019", cache_age_seconds: 36,
    cache_ttl_remaining_seconds: 240, cache_category: "semi_static", cache_mode: "auto",
  }
  const live = { cache_hit_tier: "miss", cache_category: "semi_static", cache_mode: "auto" }
  const billed = { billed: true, cost_usd: "0.00188", routing: { mode: "require", providers: ["scrapecreators"], fallback: true } }

  /** Columns a strip occupies out of five, or "one row" when it splits evenly. */
  function filled(strip: Element): number | "one row" {
    if (strip.classList.contains("lg:grid-flow-col")) return "one row"
    expect(strip).toHaveClass("lg:grid-cols-5")
    return Array.from(strip.children).reduce((sum, { className }) => sum + Number(/lg:col-span-(\d)/.exec(className)?.[1] ?? 1), 0)
  }

  it.each([
    ["live fetch", { ...live, ...billed }, [5, 3, 3], [5, 5, 5]],
    ["seven-fact cache hit", { ...cacheHit, ...billed }, [5, 3, 7], [5, 5, "one row"]],
    ["eight-fact semantic hit", { ...cacheHit, cache_similarity: 0.93 }, [5, 8], [5, "one row"]],
    ["metadata only", { ...live, input: null, output: null }, [5, 3], [5, 5]],
    ["billing, routing and retries", { ...billed, retry_count: 2 }, [5, 4], [5, 5]],
    ["live bypass", { cache_hit_tier: "bypass", cache_bypass_reason: "cache_mode_live", cache_mode: "live" }, [5, 2], [5, 5]],
  ])("fills every row and borders every cell: %s", (_name, fields, counts, columns) => {
    const { container } = render(<TraceDetailSummary trace={mapTraceDetail(traceDetailFixture(fields))} attempt={null} />)
    const strips = Array.from(container.querySelectorAll("dl"))
    expect(strips.map((strip) => strip.children.length)).toEqual(counts)
    expect(strips.map(filled)).toEqual(columns)
    for (const cell of strips.flatMap((strip) => Array.from(strip.children))) {
      expect(cell).toHaveClass("border-t", "border-l")
      expect(cell.className).not.toMatch(/border-[tl]-0/)
    }
  })

  it("shows only the attempt's own strip when scoped to a provider", () => {
    const trace = mapTraceDetail(aggregatedTraceDetailFixture())
    const attempt = deriveProviderAttempts(trace.stages, trace.provider)[0]!
    const { container } = render(<TraceDetailSummary trace={trace} attempt={attempt} />)
    expect(container.querySelectorAll("dl")).toHaveLength(1)
    expect(screen.getByText("Provider latency")).toBeInTheDocument()
  })
})
