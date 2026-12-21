import { describe, expect, it } from "vitest"
import { render, screen } from "@testing-library/react"
import { CacheTierBadge } from "./CacheTierBadge"

describe("CacheTierBadge", () => {
  it("renders a bordered 11px Tag pill by default and plain inline value text for variant='value'", () => {
    render(
      <div>
        <CacheTierBadge tier="exact" />
        <CacheTierBadge variant="value" tier="hybrid" similarity={0.95} title="matched query" />
        <CacheTierBadge variant="value" tier="bypass" bypassReason="cache_mode_live" />
      </div>
    )

    const pill = screen.getByText("Exact match")
    expect(pill).toHaveClass("border", "text-[11px]", "text-[var(--accent-seafoam)]")

    const hitValue = screen.getByText("Hybrid 95%")
    expect(hitValue).toHaveClass("font-medium", "text-[var(--accent-seafoam)]", "tnum")
    expect(hitValue).not.toHaveClass("border")
    expect(hitValue).not.toHaveClass("text-[11px]")
    expect(hitValue).toHaveAttribute("title", "matched query")

    const liveValue = screen.getByText("Live")
    expect(liveValue).toHaveClass("text-[var(--text-strong)]", "tnum")
    expect(liveValue).not.toHaveClass("border")
    expect(liveValue).not.toHaveClass("text-[11px]")
    expect(liveValue).toHaveAttribute("title", "Bypassed by Live cache mode")
  })
})
