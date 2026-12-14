import { render, screen } from "@testing-library/react"
import { describe, expect, it } from "vitest"
import { LoadingRows } from "./LoadingRows"

describe("LoadingRows", () => {
  it("announces its label once and draws the requested number of hidden bars", () => {
    const { container } = render(<LoadingRows label="Loading keys…" rows={4} />)
    expect(screen.getByRole("status")).toHaveTextContent("Loading keys…")
    expect(container.querySelectorAll('[aria-hidden="true"]')).toHaveLength(4)
  })
})
