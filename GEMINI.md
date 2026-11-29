<!-- CODEGRAPH_START -->
## CodeGraph

In repositories indexed by CodeGraph (a `.codegraph/` directory exists at the repo root), reach for it BEFORE grep/find or reading files when you need to understand or locate code:

- **MCP tool** (when available): `codegraph_explore` answers most code questions in one call — the relevant symbols' verbatim source plus the call paths between them, including dynamic-dispatch hops grep can't follow. Name a file or symbol in the query to read its current line-numbered source. If it's listed but deferred, load it by name via tool search.
- **Shell** (always works): `codegraph explore "<symbol names or question>"` prints the same output.

If there is no `.codegraph/` directory, skip CodeGraph entirely — indexing is the user's decision.
<!-- CODEGRAPH_END -->

## Worktree Port Allocations

Each workspace/worktree has fixed, isolated ports defined in its root `.env` to prevent port collisions between concurrently running agents:

| Workspace | Worktree Directory | MCP Server (`POLYWEB_MCP_PORT`) | Backend API (`POLYWEB_API_PORT`) | UI Dev (`VITE_PORT`) |
| :--- | :--- | :--- | :--- | :--- |
| **Main** | `polyweb` | `8000` | `8001` | `5174` |
| **WT 1** | `polyweb_wt_1` | `8010` | `8011` | `5175` |
| **WT 2** | `polyweb_wt_2` | `8020` | `8021` | `5176` |
| **WT 3** | `polyweb_wt_3` | `8030` | `8031` | `5177` |
| **WT 4** | `polyweb_wt_4` | `8040` | `8041` | `5178` |

- **Zero hardcoding**: Always launch servers without hardcoded ports (e.g. `uv run polyweb-api`, `uv run polyweb-mcp`, `pnpm dev`). They automatically read from the local `.env`.
- **Zero merge conflicts**: Port configurations live in the local `.env` (gitignored), keeping committed files identical across all branches.

