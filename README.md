# Polyweb MCP

One dashboard, **REST API**, **CLI**, and **MCP server** for web search and page fetch across 9 providers — with smart routing, rate limits, budgets, and tiered semantic caching.

![Polyweb trace detail](polyweb-docs/src/assets/dashboard-trace-detail.png)

## Use the dashboard

1. Open the UI (main port: `http://127.0.0.1:5174`), register or sign in.
2. Open a project, then open **Playground**.
3. Type a question and press Search. Each result shows its provider and cost.
4. Switch to the Fetch tab with a URL to read the full page text.
5. Open **Activity** to see what was sent and received for each call.

Guides: [Your first search](polyweb-docs/src/content/docs/guides/first-search.mdx),
[Playground](polyweb-docs/src/content/docs/dashboard/playground.md),
[Dashboard tour](polyweb-docs/src/content/docs/dashboard/overview.md).

## Use it from an AI agent (MCP)

The data-plane MCP server exposes three tools: `search`, `fetch`, and `get_result`
(for replaying recent call payloads without re-billing). It needs a project API
key: create one in the UI under **API keys**, then connect:

```json
{ "type": "streamable-http", "url": "http://127.0.0.1:8000/mcp" }
```

Details: [Connect an agent](polyweb-docs/src/content/docs/mcp/connect.mdx),
[`search` tool](polyweb-docs/src/content/docs/mcp/search-tool.mdx),
[`fetch` tool](polyweb-docs/src/content/docs/mcp/fetch-tool.mdx),
[`get_result` tool](polyweb-docs/src/content/docs/mcp/get-result-tool.mdx),
[Authentication and keys](polyweb-docs/src/content/docs/concepts/authentication.md).

## Use it from code (REST API)

```bash
curl -X POST http://127.0.0.1:8001/search \
  -H "Authorization: Bearer <PROJECT_API_KEY>" \
  -H "Content-Type: application/json" \
  -d '{"query": "solar panel prices", "limit": 5}'
```

The same project API key also authorizes `POST /fetch`, `GET /budget`,
`GET /providers/health`, and `GET /results/{request_id}`.

Details: [REST overview](polyweb-docs/src/content/docs/api/overview.md),
[`POST /search`](polyweb-docs/src/content/docs/api/search.md),
[`POST /fetch`](polyweb-docs/src/content/docs/api/fetch.md),
[Examples](polyweb-docs/src/content/docs/api/examples.md).

## Use it from the terminal (CLI)

Polyweb ships two API-backed CLIs: `polyweb` for search and fetch, and
`polyweb-admin` for projects, API keys, vault credentials, pools, providers,
limits, settings, caching, traces, usage, retention, and updates. Both output
human-readable text in a terminal and switch to JSON automatically when piped.

```bash
# Search and fetch with a project API key
uv run polyweb config set --api-url http://127.0.0.1:8001 --activate
printf '%s\n' "$POLYWEB_API_KEY" | uv run polyweb config set-api-key --api-key-stdin
uv run polyweb search "solar panel prices" --limit 5
uv run polyweb fetch https://example.com --raw

# Control-plane administration with a human account session
uv run polyweb-admin auth login --api-url http://127.0.0.1:8001 --email admin@example.com
uv run polyweb-admin projects list
uv run polyweb-admin providers list
```

Details: [Search & fetch CLI (`polyweb`)](polyweb-docs/src/content/docs/cli/search-and-fetch.md),
[Admin CLI (`polyweb-admin`)](polyweb-docs/src/content/docs/cli/admin.md).

## Administer it from an AI agent (Admin MCP)

`polyweb-admin-mcp` is an opt-in control-plane MCP server exposing up to 86
administrative tools across 15 toolsets (80 enabled by default) with live human
JWT verification (rejecting `fs_live_*` keys), `--read-only`, `--toolsets`,
`--no-destructive`, default-off `--allow-secret-writes`, and `confirm: true`
destructive guards.

Start it alongside the Docker stack with the opt-in `admin-mcp` profile
(`http://127.0.0.1:8010/mcp`; default `docker compose up` is unchanged), or run
it locally over `stdio`:

```bash
docker compose --profile admin-mcp up --build -d
# Or local stdio reusing your logged-in polyweb-admin profile:
uv run polyweb-admin-mcp --read-only
```

Details: [Admin MCP server](polyweb-docs/src/content/docs/mcp/admin.mdx).

## Caching and result replay

Polyweb caches exact searches, optional semantic/hybrid search matches (SQLite or
fingerprint-scoped Qdrant collections with OpenAI-compatible, TEI, FastEmbed, or
Cohere models), and canonical fetched URLs in a companion SQLite database.
Volatility classification keeps live prices and scores fresh, scopes isolate
entries per account or per project, and individual projects can override the
reranker and volatility classifier models. Recent non-ZDR results can also be
replayed without re-billing via `GET /results/{request_id}` or the MCP
`get_result` tool.

Details: [Caching and result replay](polyweb-docs/src/content/docs/concepts/caching.md),
[System cache](polyweb-docs/src/content/docs/dashboard/system-cache.md),
[Project settings and caching](polyweb-docs/src/content/docs/dashboard/project.md).

## Providers

Brave (search only), Exa, Firecrawl, Tavily, Parallel, You.com, Keenable
(keyless tier or key), Tinyfish, Serper.dev. Keys live in the encrypted vault through
the dashboard, never in `.env`.

Details: [Request options](polyweb-docs/src/content/docs/providers/request-options.md),
[Rate limits and budgets](polyweb-docs/src/content/docs/concepts/limits-and-budgets.md).

## Setup (5 minutes)

Needs: Python `>= 3.12, < 3.14`, [uv](https://docs.astral.sh/uv/),
Node.js `>= 20`, [pnpm](https://pnpm.io/).

```bash
git clone https://github.com/polyweb-dev/polyweb-mcp.git
cd polyweb-mcp
cp .env.example .env
# In .env set: POLYWEB_AUTH_JWT_SECRET (32+ random chars),
# POLYWEB_API_PORT and POLYWEB_MCP_PORT (no defaults; missing = error).
uv sync
uv run polyweb-db upgrade
uv run polyweb-api
```

New terminal, start the dashboard:

```bash
cd polyweb-ui
pnpm install
pnpm dev
```

Open the printed URL (main: `http://127.0.0.1:5174`). Sign in, open a
project, and search. Full steps: [Manual setup](polyweb-docs/src/content/docs/setup/manual.md),
[Configuration](polyweb-docs/src/content/docs/setup/configuration.md).
Docker and contributing:
[Quick start](polyweb-docs/src/content/docs/quick-start.mdx),
[Contributing](polyweb-docs/src/content/docs/reference/contributing.md).

## Project layout

```
polyweb-mcp/
├── src/polyweb/      # backend: adapters, routers, CLIs, MCP servers, vault, cache
├── polyweb-ui/       # React dashboard
├── polyweb-docs/     # docs site (Starlight; README links here)
├── polyweb-landing/  # marketing site
└── tests/            # unit, integration, and BDD tests
```

Checks: backend `uv run pytest`; UI `pnpm test` from `polyweb-ui`;
docs `pnpm build` from `polyweb-docs`.

More: [Security](polyweb-docs/src/content/docs/reference/security.md).

## License

Polyweb's original application code uses the [Apache License 2.0](LICENSE).
Bundled skills and third-party materials retain their own licenses.
See [Licensing scope](LICENSING.md) for the exceptions.
Distribution details appear in [Third-party notices](THIRD_PARTY_NOTICES.md).
Project credits appear in [Contributors](CONTRIBUTORS.md).

## Code complexity analysis

[Crapper](https://github.com/unclebob/crapper) is available in an optional development group.
Analyze the Python backend and all three UI projects from the repository root:

```bash
uv run --group crapper crapper --no-coverage src/polyweb polyweb-ui/src polyweb-landing/src polyweb-docs/src
```

This reports complexity only; CRAP scores require coverage. Crapper writes its latest
snapshot to `.metrics/crap.edn`. See its documentation for coverage options; its default
coverage mode runs tests and may install missing tools.
