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
})
