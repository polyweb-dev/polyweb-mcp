import { describe, expect, it, vi } from "vitest"
import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { InlineAlert } from "./InlineAlert"
import { InlineNotice } from "./InlineNotice"

describe("InlineAlert", () => {
  it("announces the failure and runs its recovery action", async () => {
    const onAction = vi.fn()
    render(<InlineAlert text="Settings changed" actionLabel="Reload settings" onAction={onAction} />)
    expect(screen.getByRole("alert")).toHaveTextContent("Settings changed")
    await userEvent.click(screen.getByRole("button", { name: "Reload settings" }))
    expect(onAction).toHaveBeenCalledTimes(1)
  })

  it("shows no button without an action and disables a busy one", () => {
    const { rerender } = render(<InlineAlert text="Could not save" />)
    expect(screen.queryByRole("button")).toBeNull()
    rerender(<InlineAlert text="Could not load" actionLabel="Retry" onAction={() => {}} disabled />)
    expect(screen.getByRole("button", { name: "Retry" })).toBeDisabled()
  })
})

describe("InlineNotice", () => {
  it("renders a polite status warning", () => {
    render(<InlineNotice>Restart required</InlineNotice>)
    expect(screen.getByRole("status")).toHaveTextContent("Restart required")
  })
})
