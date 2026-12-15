import { describe, expect, it } from "vitest"
import { render, screen } from "@testing-library/react"
import { mapTraceDetail } from "@/domains/activity"
import { traceDetailFixture } from "@/test/fixtures/activity"
import { TraceDetailError } from "./TraceDetailError"

describe("TraceDetailError", () => {
  it("repro #246/visual audit: does not leak raw snake_case error code or raw backend jargon into visible UI", () => {
    const trace = mapTraceDetail(traceDetailFixture())
    const error = {
      type: "budget_exhausted",
      message: "Exa budget exhausted; vendor call skipped",
    }
    const { container } = render(<TraceDetailError trace={trace} error={error} compact />)
    expect(container.textContent).not.toContain("budget_exhausted")
    expect(container.textContent).not.toMatch(/vendor call skipped/i)

    render(<TraceDetailError trace={trace} error={error} />)
    const alert = screen.getByRole("alert")
    expect(alert.textContent).not.toContain("budget_exhausted")
    expect(alert.textContent).not.toMatch(/vendor call skipped/i)
  })
})
