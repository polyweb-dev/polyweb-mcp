import { describe, expect, it, vi } from "vitest"
import { render, screen, within } from "@testing-library/react"
import { SampleProjectPreview } from "./SampleProjectPreview"

describe("SampleProjectPreview", () => {
  it("repro #258/#260: keeps Time and Latency cells on a single line", () => {
    render(<SampleProjectPreview onClose={vi.fn()} />)
    const table = screen.getByRole("table", { name: "Sample recent activity" })
    const rows = within(table).getAllByRole("row").slice(1)
    expect(rows.length).toBeGreaterThan(0)
    for (const row of rows) {
      const cells = within(row).getAllByRole("cell")
      expect(cells[0]).toHaveClass("whitespace-nowrap")
      expect(cells[3]).toHaveClass("whitespace-nowrap")
    }
  })
})
