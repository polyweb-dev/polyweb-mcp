/**
 * Ready-to-paste setup for connecting an agent or a script to Polyweb with a
 * project API key. The MCP server listens on its own port (8000 by default,
 * `/mcp`), and REST search runs on the same origin as this dashboard.
 */

/** Placeholder shown where the raw key is not available any more. */
export const API_KEY_PLACEHOLDER = "YOUR_POLYWEB_API_KEY"

/** Default MCP port of a Polyweb stack (Docker `MCP_PORT`, `POLYWEB_MCP_PORT`). */
const DEFAULT_MCP_PORT = "8000"

export interface AgentEndpoints {
  /** Streamable HTTP address of the MCP server. */
  mcpUrl: string
  /** Origin that serves `POST /search` and `POST /fetch`. */
  restOrigin: string
}

export interface AgentSnippet {
  id: string
  label: string
  /** One line that says where the snippet goes. */
  hint: string
  code: string
}

interface LocationLike {
  protocol: string
  hostname: string
  origin: string
}

/**
 * The MCP address comes from `VITE_POLYWEB_MCP_URL` when a deployment sets it
 * (a reverse proxy, another host). Otherwise it is this host on the MCP port:
 * `VITE_POLYWEB_MCP_PORT`, which `vite.config.ts` fills from the worktree's
 * `POLYWEB_MCP_PORT`, or the default 8000.
 */
export function agentEndpoints(
  location: LocationLike = window.location,
  configuredMcpUrl: string | undefined = import.meta.env.VITE_POLYWEB_MCP_URL as string | undefined,
  configuredMcpPort: string | undefined = import.meta.env.VITE_POLYWEB_MCP_PORT as string | undefined,
): AgentEndpoints {
  const configured = configuredMcpUrl?.trim()
  const port = configuredMcpPort?.trim() ?? ""
  const mcpPort = /^\d{1,5}$/.test(port) ? port : DEFAULT_MCP_PORT
  const mcpUrl = configured ? configured : `${location.protocol}//${location.hostname}:${mcpPort}/mcp`
  return { mcpUrl, restOrigin: location.origin }
}

function json(value: unknown): string {
  return JSON.stringify(value, null, 2)
}

/** Setup for each supported client, with the key filled in. */
export function agentSnippets(apiKey: string, { mcpUrl, restOrigin }: AgentEndpoints): AgentSnippet[] {
  const bearer = `Bearer ${apiKey}`
  return [
    {
      id: "claude-code",
      label: "Claude Code",
      hint: "Run once in a terminal. Claude Code saves the server for your user",
      code: `claude mcp add --transport http --scope user polyweb ${mcpUrl} --header "Authorization: ${bearer}"`,
    },
    {
      id: "cursor",
      label: "Cursor",
      hint: "Add to ~/.cursor/mcp.json, then turn the server on in Cursor settings",
      code: json({ mcpServers: { polyweb: { url: mcpUrl, headers: { Authorization: bearer } } } }),
    },
    {
      id: "vscode",
      label: "VS Code",
      hint: "Run MCP: Open User Configuration in VS Code and add this. Keep the key out of workspace files, which are often committed",
      code: json({ servers: { polyweb: { type: "http", url: mcpUrl, headers: { Authorization: bearer } } } }),
    },
    {
      id: "codex",
      label: "Codex",
      hint: "Run both lines, and add the export line to ~/.zshrc or ~/.bashrc (on Windows, set POLYWEB_API_KEY as a user environment variable): Codex stores only the variable name, so the key must outlive this shell",
      code: `export POLYWEB_API_KEY="${apiKey}"\ncodex mcp add polyweb --url ${mcpUrl} --bearer-token-env-var POLYWEB_API_KEY`,
    },
    {
      id: "curl",
      label: "curl",
      hint: "Call search straight from a script",
      code: [
        `curl -X POST ${restOrigin}/search \\`,
        `  -H "Authorization: ${bearer}" \\`,
        `  -H "Content-Type: application/json" \\`,
        `  -d '{"query": "solar panel prices", "limit": 5}'`,
      ].join("\n"),
    },
  ]
}
