import { describe, expect, it } from "vitest"
import { render, screen } from "@testing-library/react"
import { mapTraceDetail } from "@/domains/activity"
import { traceDetailFixture } from "@/test/fixtures/activity"
import { LoadingRows } from "@/shared/ui/LoadingRows"
import { TraceDetailSummary } from "./TraceDetailSummary"

describe("Trace detail layout (#272 §3.3–3.4)", () => {
  it("lays the cache row on the same grid as the rows above it", () => {
    const trace = mapTraceDetail(traceDetailFixture({ cache_hit_tier: "miss", cache_mode: "auto", cache_category: "dynamic" }))
    render(<TraceDetailSummary trace={trace} attempt={null} />)
    const strip = screen.getByLabelText("Cache provenance")
    const rail = screen.getByText("Status").closest("dl")!
    const gridOf = (el: Element) => el.className.split(" ").filter((c) => c.includes("grid-cols"))
    expect(gridOf(strip)).toEqual(gridOf(rail))
    expect(screen.getByText("Live")).toHaveClass("text-[var(--text-strong)]")
  })

  it("shows placeholder bars, not loading text, with the label kept for screen readers", () => {
    render(<LoadingRows label="Loading provider owner…" rows={1} rowClassName="h-6" />)
    const status = screen.getByRole("status")
    expect(status.querySelector(".sr-only")).toHaveTextContent("Loading provider owner…")
    expect(status.querySelector('[aria-hidden="true"]')).toHaveClass("h-6")
  })
})
