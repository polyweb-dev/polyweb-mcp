import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { describe, expect, it, vi } from "vitest"
import type { DiscoveredModel } from "../model/modelsTypes"
import { ModelPickerList } from "./ModelPickerList"

function makeModel(index: number): DiscoveredModel {
  const id = `org/model-${String(index).padStart(3, "0")}`
  return {
    id, name: `Model ${index}`, provider: "openrouter", description: null,
    context_length: 8192, dimensions: null, pricing: null, capabilities: ["embedding"], raw_id: id,
  }
}

describe("ModelPickerList", () => {
  it("clears hidden search filter when catalog shrinks to <= 8 items", async () => {
    const big = Array.from({ length: 10 }, (_, i) => makeModel(i))
    const small = Array.from({ length: 4 }, (_, i) => makeModel(i))
    const { rerender } = render(<ModelPickerList idPrefix="t" models={big} value="" onSelect={vi.fn()} />)
    await userEvent.type(screen.getByRole("searchbox", { name: "Search models" }), "nonexistent")
    expect(screen.getByText(/No models match/)).toBeInTheDocument()

    rerender(<ModelPickerList idPrefix="t" models={small} value="" onSelect={vi.fn()} />)
    expect(screen.queryByRole("searchbox")).not.toBeInTheDocument()
    expect(screen.getByRole("radio", { name: /Model 0/ })).toBeInTheDocument()
  })

  it("pins an active selected model past index 60 so it stays visible", () => {
    const catalog = Array.from({ length: 70 }, (_, i) => makeModel(i))
    render(<ModelPickerList idPrefix="t" models={catalog} value="org/model-065" onSelect={vi.fn()} />)
    const selected = screen.getByRole("radio", { name: /Model 65/ })
    expect(selected).toBeChecked()
  })
})
