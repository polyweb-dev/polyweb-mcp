import { render, screen } from "@testing-library/react"
import { describe, expect, it } from "vitest"
import { LoadingRows } from "./LoadingRows"

describe("LoadingRows", () => {
  it("announces its label once and draws the requested number of hidden bars", () => {
    const { container } = render(<LoadingRows label="Loading keys…" rows={4} />)
    expect(screen.getByRole("status")).toHaveTextContent("Loading keys…")
    expect(container.querySelectorAll('[aria-hidden="true"]')).toHaveLength(4)
  })

  it("clamps per-row opacity so rows beyond 5 remain visible", () => {
    const { container } = render(<LoadingRows label="Loading…" rows={6} />)
    const bars = Array.from(container.querySelectorAll<HTMLElement>('[aria-hidden="true"]'))
    const lastBar = bars.at(-1)
    expect(lastBar).toBeDefined()
    expect(Number(lastBar?.style.opacity || "1")).toBeGreaterThan(0)
  })

  it("does not apply animate-pulse directly onto bars with inline opacity (which inverts pulse phase on row 4)", () => {
    const { container } = render(<LoadingRows label="Loading keys…" rows={4} />)
    const colliding = Array.from(container.querySelectorAll<HTMLElement>(".animate-pulse"))
      .filter((el) => el.style.opacity !== "")
    expect(colliding).toHaveLength(0)
  })

  it("keeps the label for screen readers and shows bars rather than loading text", () => {
    render(<LoadingRows label="Loading provider owner…" rows={1} rowClassName="h-6" />)
    const status = screen.getByRole("status")
    expect(status.querySelector(".sr-only")).toHaveTextContent("Loading provider owner…")
    expect(status.querySelector('[aria-hidden="true"]')).toHaveClass("h-6")
  })

  it("keeps the default bar height when a caller overrides only the width", () => {
    const { container } = render(<LoadingRows label="Loading…" rows={1} rowClassName="max-w-80" />)
    const bar = container.querySelector('[aria-hidden="true"]')
    expect(bar).toHaveClass("max-w-80")
    expect(bar).toHaveClass("h-9")
  })
})
