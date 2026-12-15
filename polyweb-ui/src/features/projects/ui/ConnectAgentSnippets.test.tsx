import { afterEach, describe, expect, it, vi } from "vitest"
import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { ConnectAgentSnippets } from "./ConnectAgentSnippets"

describe("ConnectAgentSnippets", () => {
  afterEach(() => {
    vi.restoreAllMocks()
  })

  it("shows Claude Code setup with the key first and switches to Cursor", async () => {
    render(<ConnectAgentSnippets apiKey="pw_live_123" />)
    expect(screen.getByLabelText("Claude Code setup")).toHaveTextContent("claude mcp add")
    expect(screen.getByLabelText("Claude Code setup")).toHaveTextContent("Bearer pw_live_123")
    await userEvent.setup().click(screen.getByRole("tab", { name: "Cursor" }))
    expect(screen.getByLabelText("Cursor setup")).toHaveTextContent("mcpServers")
    expect(screen.getByRole("button", { name: "Copy Cursor setup" })).toBeInTheDocument()
  })

  it("copies the active tab snippet and resets the Copied state when switching tabs", async () => {
    const user = userEvent.setup()
    const writeText = vi.spyOn(navigator.clipboard, "writeText").mockResolvedValue(undefined)
    render(<ConnectAgentSnippets apiKey="pw_live_123" />)

    const copyClaude = screen.getByRole("button", { name: "Copy Claude Code setup" })
    await user.click(copyClaude)
    expect(writeText).toHaveBeenCalledWith(expect.stringContaining("claude mcp add"))
    expect(copyClaude).toHaveTextContent("Copied")

    // Switching to Cursor must reset the button back to "Copy" (Cursor was never copied).
    await user.click(screen.getByRole("tab", { name: "Cursor" }))
    expect(screen.getByRole("button", { name: "Copy Cursor setup" })).toHaveTextContent(/^Copy$/)
  })

  it("announces copy confirmation to screen readers via a status live region", async () => {
    const user = userEvent.setup()
    vi.spyOn(navigator.clipboard, "writeText").mockResolvedValue(undefined)
    render(<ConnectAgentSnippets apiKey="pw_live_123" />)

    await user.click(screen.getByRole("button", { name: "Copy Claude Code setup" }))
    expect(screen.getByRole("status")).toHaveTextContent(/copied/i)
  })

  it("says how to copy by hand when the clipboard write fails, without the key", async () => {
    const user = userEvent.setup()
    vi.spyOn(navigator.clipboard, "writeText").mockRejectedValue(new Error("insecure origin"))
    render(<ConnectAgentSnippets apiKey="pw_live_123" />)
    await user.click(screen.getByRole("button", { name: "Copy Claude Code setup" }))
    expect(screen.getByRole("status")).toHaveTextContent("Copy failed. Select the Claude Code setup and copy it by hand")
    expect(screen.getByRole("status")).not.toHaveTextContent("pw_live_123")
  })
})
