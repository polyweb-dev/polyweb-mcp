import { describe, expect, it } from "vitest"
import { API_KEY_PLACEHOLDER, agentEndpoints, agentSnippets } from "./agentSnippets"

const LOCATION = { protocol: "https:", hostname: "polyweb.example", origin: "https://polyweb.example" } as Location

describe("agentSnippets", () => {
  it("derives the MCP URL from the page host unless one is configured", () => {
    expect(agentEndpoints(LOCATION, undefined)).toEqual({
      mcpUrl: "https://polyweb.example:8000/mcp",
      restOrigin: "https://polyweb.example",
    })
    expect(agentEndpoints(LOCATION, "https://mcp.example/mcp").mcpUrl).toBe("https://mcp.example/mcp")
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
})
