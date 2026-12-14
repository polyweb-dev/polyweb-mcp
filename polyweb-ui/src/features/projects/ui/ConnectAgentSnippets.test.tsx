import { describe, expect, it } from "vitest"
import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { ConnectAgentSnippets } from "./ConnectAgentSnippets"

describe("ConnectAgentSnippets", () => {
  it("shows Claude Code setup with the key first and switches to Cursor", async () => {
    render(<ConnectAgentSnippets apiKey="pw_live_123" />)
    expect(screen.getByLabelText("Claude Code setup")).toHaveTextContent("claude mcp add")
    expect(screen.getByLabelText("Claude Code setup")).toHaveTextContent("Bearer pw_live_123")
    await userEvent.setup().click(screen.getByRole("tab", { name: "Cursor" }))
    expect(screen.getByLabelText("Cursor setup")).toHaveTextContent("mcpServers")
    expect(screen.getByRole("button", { name: "Copy Cursor setup" })).toBeInTheDocument()
  })
})
