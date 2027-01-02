import { render, screen } from "@testing-library/react"
import { describe, expect, it } from "vitest"
import { BalanceCell } from "./BalanceCell"
import { PercentLeft } from "./PercentLeft"

const now = Date.parse("2026-09-06T10:15:00Z")

describe("BalanceCell", () => {
  it("shows the figure and one short caption, with the source and exact time on hover", () => {
    const { container } = render(<BalanceCell figure={{ amount: "$37.50", total: "$50.00", unit: null, usd: null }} status={null}
      caption={["Manual"]} details={["Set manually", null]} observedAt="2026-09-06T10:05:00Z" now={now} />)
    expect(container.textContent).toBe("$37.50 / $50.00Manual · 10 min ago")
    const cell = container.firstElementChild as HTMLElement
    expect(cell.title.split("\n")[0]).toBe("Set manually")
    expect(cell.title.split("\n")).toHaveLength(2)
    expect(container.querySelector('[role="progressbar"]')).toBeNull()
  })

  it("adds left to a figure without a total unless it already reads as remaining", () => {
    const { container, rerender } = render(<BalanceCell figure={{ amount: "$4.50", total: null, unit: null, usd: null }} status={null} observedAt={null} now={now} />)
    expect(container.textContent).toBe("$4.50 left")
    rerender(<BalanceCell figure={{ amount: "$192.33 left", total: null, unit: null, phrased: true, usd: null }} status={null} observedAt={null} now={now} />)
    expect(container.textContent).toBe("$192.33 left")
    expect((container.firstElementChild as HTMLElement).hasAttribute("title")).toBe(false)
  })

  it("marks a vendor 402 as out of credits in the danger tone and keeps quiet states muted", () => {
    const { rerender } = render(<BalanceCell figure={{ amount: "0", total: null, unit: "credits", usd: null }} status={null} out caption={["0 credits left"]} observedAt={null} now={now} />)
    expect(screen.getByText("Out of credits")).toHaveClass("text-[var(--status-danger)]")
    expect(screen.getByText("0 credits left")).toBeInTheDocument()
    rerender(<BalanceCell figure={null} status="Not set" observedAt={null} now={now} />)
    expect(screen.getByText("Not set")).toHaveClass("text-[var(--muted)]")
  })

  it("tones a rate window percent by the retired bar bands", () => {
    render(<><PercentLeft percent={100} /><PercentLeft percent={50} /><PercentLeft percent={10} /></>)
    expect(screen.getByText("100%")).toHaveClass("tnum", "text-[var(--status-healthy)]")
    expect(screen.getByText("50%")).toHaveClass("text-[var(--status-warning)]")
    expect(screen.getByText("10%")).toHaveClass("text-[var(--status-danger)]")
  })

  it("shows a visible Stale tag and team label while keeping unknown distinct from exhausted", () => {
    const { container, rerender } = render(
      <BalanceCell
        figure={{ amount: "25,000", total: null, unit: "credits", usd: "≈ $47.00 value" }}
        status={null}
        stale
        caption={["Team Alpha"]}
        observedAt="2026-09-06T10:05:00Z"
        now={now}
      />,
    )
    expect(container.textContent).toContain("25,000 credits left")
    expect(screen.getByText("Stale")).toBeInTheDocument()
    expect(screen.getByText(/Team Alpha/)).toBeInTheDocument()
    expect(screen.queryByText("Out of credits")).toBeNull()

    rerender(<BalanceCell figure={null} status="Not synced" observedAt={null} now={now} />)
    expect(screen.getByText("Not synced")).toBeInTheDocument()
    expect(screen.queryByText("Out of credits")).toBeNull()
  })
})
