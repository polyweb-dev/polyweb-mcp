import { describe, expect, it } from "vitest"
import { API_KEY_PLACEHOLDER, agentEndpoints, agentSnippets } from "./agentSnippets"

const LOCATION = { protocol: "https:", hostname: "polyweb.example", origin: "https://polyweb.example" }

describe("agentSnippets", () => {
  it("derives the MCP URL from the page host unless one is configured", () => {
    expect(agentEndpoints(LOCATION, undefined, undefined)).toEqual({
      mcpUrl: "https://polyweb.example:8000/mcp",
      restOrigin: "https://polyweb.example",
    })
    expect(agentEndpoints(LOCATION, "https://mcp.example/mcp").mcpUrl).toBe("https://mcp.example/mcp")
  })

  it("uses the stack's remapped MCP port when no MCP URL is configured", () => {
    expect(agentEndpoints(LOCATION, undefined, "8230").mcpUrl).toBe("https://polyweb.example:8230/mcp")
    expect(agentEndpoints(LOCATION, "", " 8230 ").mcpUrl).toBe("https://polyweb.example:8230/mcp")
    expect(agentEndpoints(LOCATION, "https://mcp.example/mcp", "8230").mcpUrl).toBe("https://mcp.example/mcp")
  })

  it("falls back to port 8000 when the configured port is empty or not a number", () => {
    for (const port of [undefined, "", "abc", "8230/evil"]) {
      expect(agentEndpoints(LOCATION, undefined, port).mcpUrl).toBe("https://polyweb.example:8000/mcp")
    }
  })

  it("fills the key and URL into every snippet", () => {
    const snippets = agentSnippets("pw_secret", { mcpUrl: "https://m/mcp", restOrigin: "https://r" })
    expect(snippets.map((snippet) => snippet.id)).toEqual(["claude-code", "cursor", "vscode", "codex", "curl"])
    for (const snippet of snippets) {
      expect(snippet.code).toContain("pw_secret")
      expect(snippet.code).not.toContain(API_KEY_PLACEHOLDER)
    }
    expect(snippets[0].code).toContain("https://m/mcp")
    expect(snippets[4].code).toContain("https://r/search")
    expect(JSON.parse(snippets[1].code).mcpServers.polyweb.headers.Authorization).toBe("Bearer pw_secret")
  })

  it("does not instruct users to paste a live API key into git-tracked workspace .vscode/mcp.json", () => {
    const snippets = agentSnippets("pw_secret", { mcpUrl: "https://m/mcp", restOrigin: "https://r" })
    const vscode = snippets.find((snippet) => snippet.id === "vscode")
    expect(vscode).toBeDefined()
    const embedsLiveKeyInWorkspaceFile =
      vscode !== undefined &&
      vscode.hint.includes(".vscode/mcp.json") &&
      vscode.code.includes("pw_secret")
    expect(embedsLiveKeyInWorkspaceFile).toBe(false)
  })
})
