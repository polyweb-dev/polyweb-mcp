# Polyweb MCP

**Decoupled search grounding for AI agents and apps.** One **REST API**, **CLI**, and **MCP server** for web search and page fetch across 10 providers—with rule-based routing, failover, rate limits, budgets, and full call traces.

> **Self-hosted today (Apache-2.0, BYOK)** · **Smart routing & Cloud hosted coming soon**

![Polyweb rule-based provider routing across nine providers](polyweb-docs/src/assets/dashboard-project-providers.png)

## Why decoupled search grounding?

Most AI agents rely on web search bundled inside an LLM API—locking retrieval policy, provider pricing, rate limits, and context formatting inside a single black box. Moving search out of the model into an independent gateway (**decoupled search grounding**) gives you full control over cost, reliability, and output quality while keeping your reasoning model portable.

While Polyweb was built independently before the paper was published, DoorDash Engineering's [*Decoupling Search from Reasoning: A Vendor-Agnostic Grounding Architecture for LLM Agents*](https://arxiv.org/abs/2606.18947) validated this exact pattern in production—reporting **over 98% lower search-provider costs** at the same accuracy on e-commerce query-understanding workloads, and **91% lower search costs** at near-native accuracy (86.1% vs. 87.7%) on SimpleQA by routing through an MCP grounding gateway.

Benchmarks like the [**Artificial Analysis Search API Index**](https://artificialanalysis.ai/agents/search-api) reinforce why provider choice matters: real agent spend is **Cost per Task** (Search API cost + downstream LLM token cost). Across standardized agent benchmarks, total cost per task spans **several-fold** across providers depending on pricing and how cleanly results are extracted—cleaner, focused context can cut downstream LLM token burn enough to lower overall spend. With Polyweb, you route each workload to the right provider with your own API keys instead of rewriting integrations.

## Routing, failover, and budgets

- **Rule-based routing (available today)**: Set per-project, per-operation (`search` and `fetch` separately) strategies—**Free first**, **Lowest cost**, or **Custom** drag-and-drop order. Polyweb automatically routes around `429`s, spent budgets, open circuit breakers, and timeouts, or runs multi-provider **fanout** with Reciprocal Rank Fusion (RRF).
- **Smart routing (coming soon)**: Automatic query- and intent-aware routing that selects the best provider per query for quality, latency, and total task cost.
- **Cost & limit controls**: Enforce per-pool request rates and USD budgets up front, inspect every call's waterfall and normalized cost in **Activity**, and check live headroom via `GET /budget` and `GET /providers/health`.

Details: [Routing](polyweb-docs/src/content/docs/concepts/routing.mdx),
[Rate limits and budgets](polyweb-docs/src/content/docs/concepts/limits-and-budgets.md),
[Project providers](polyweb-docs/src/content/docs/dashboard/project-providers.md).

## Three interfaces, one project key

### 1. AI agents (MCP)

The data-plane MCP server exposes four tools—`search`, `fetch`, `get_result` (replay recent call payloads without re-billing), and `describe_provider_options` (progressive on-demand schema discovery for `providerOptions`, also available via `polyweb://provider-options/{operation}` resource templates)—using a scoped project API key (`fs_live_*`):

```json
{ "type": "streamable-http", "url": "http://127.0.0.1:8000/mcp" }
```

Details: [Connect an agent](polyweb-docs/src/content/docs/mcp/connect.mdx),
[`search` tool](polyweb-docs/src/content/docs/mcp/search-tool.mdx),
[`fetch` tool](polyweb-docs/src/content/docs/mcp/fetch-tool.mdx),
[`get_result` tool](polyweb-docs/src/content/docs/mcp/get-result-tool.mdx).

### 2. Application code (REST API)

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

### 3. Terminal & automation (CLI)

Polyweb ships two API-backed CLIs: `polyweb` for search and fetch, and
`polyweb-admin` for projects, API keys, vault credentials, pools, providers,
limits, settings, caching, traces, usage, retention, and updates. Both output
human-readable text in a terminal and switch to JSON automatically when piped.

```bash
# Search, fetch, offline option discovery, and replay with a project API key
uv run polyweb config set --api-url http://127.0.0.1:8001 --activate
printf '%s\n' "$POLYWEB_API_KEY" | uv run polyweb config set-api-key --api-key-stdin
uv run polyweb options search tavily
uv run polyweb search "solar panel prices" --limit 5 --slim --compact
uv run polyweb fetch https://example.com --raw
uv run polyweb result <REQUEST_ID> --view summary

# Control-plane administration with a human account session
uv run polyweb-admin auth login --api-url http://127.0.0.1:8001 --email admin@example.com
uv run polyweb-admin projects list
uv run polyweb-admin providers list
```

Details: [Search & fetch CLI (`polyweb`)](polyweb-docs/src/content/docs/cli/search-and-fetch.md),
[Admin CLI (`polyweb-admin`)](polyweb-docs/src/content/docs/cli/admin.md).

## Tenant-isolated caching and result replay

For high-repeat agent workloads, Polyweb includes an optional, customer-scoped three-tier cache (L1 exact, L2 semantic/hybrid via SQLite or fingerprint-scoped Qdrant collections, and L3 canonical URL fetch cache). Entries belong strictly to your own account—never shared across customers—and can be locked to `project` scope. Volatility classification keeps real-time topics (prices, scores, news) live, and individual projects can override reranker and volatility classifier models.

![Polyweb cache analytics dashboard (sample 7-day data)](polyweb-docs/src/assets/dashboard-cache.png)

Recent non-ZDR responses can also be replayed within the project without re-calling a provider via `GET /results/{request_id}` or the MCP `get_result` tool.

Details: [Caching and result replay](polyweb-docs/src/content/docs/concepts/caching.md),
[Usage & cache analytics](polyweb-docs/src/content/docs/dashboard/usage.md),
[System cache](polyweb-docs/src/content/docs/dashboard/system-cache.md),
[Project settings and caching](polyweb-docs/src/content/docs/dashboard/project.md).

## Administer it from an AI agent (Admin MCP)

`polyweb-admin-mcp` is an opt-in control-plane MCP server exposing up to 94
administrative actions across 16 toolsets (86 enabled by default) through a
4-tool progressive discovery gateway (`admin_discover`, `admin_read`,
`admin_write`, `admin_destructive`, ~513 tokens including instructions;
`--mode direct` opt-in) with live human JWT verification (rejecting `fs_live_*`
keys), `--read-only`, `--toolsets`, `--no-destructive`, default-off
`--allow-secret-writes`, and `confirm: true` destructive guards.

```bash
docker compose --profile admin-mcp up --build -d
# Or local stdio reusing your logged-in polyweb-admin profile:
uv run polyweb-admin-mcp --read-only
```

Details: [Admin MCP server](polyweb-docs/src/content/docs/mcp/admin.mdx).

## Providers (BYOK)

Polyweb calls every provider's official API with your own keys stored in the
encrypted vault (never in `.env`), so usage runs directly on your accounts under
each provider's terms:

**Brave** (search only), **Exa**, **Firecrawl**, **Keenable** (keyless tier or
key), **Parallel**, **ScrapeCreators** (staged disabled by default, `enable_mask=6`),
**Serper.dev**, **Tavily** (keyless tier or key), **Tinyfish**, and **You.com**.

Details: [Provider overview](polyweb-docs/src/content/docs/providers/overview.mdx),
[Provider reference](polyweb-docs/src/content/docs/providers/reference.md),
[Request options](polyweb-docs/src/content/docs/providers/request-options.md),
[ScrapeCreators guide & 214-operation catalog](polyweb-docs/src/content/docs/providers/scrapecreators.md).

## Self-host in 5 minutes (Cloud hosted coming soon)

Polyweb is open-source and **self-hosted today** (via Docker Compose or manual
setup). A **managed cloud-hosted offering is coming soon**.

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

Open the printed URL (main: `http://127.0.0.1:5174`), sign in, open a project,
and run a search in **Playground** or inspect calls in **Activity**.

Full guides: [Quick start (Docker)](polyweb-docs/src/content/docs/quick-start.mdx),
[Your first search](polyweb-docs/src/content/docs/guides/first-search.mdx),
[Manual setup](polyweb-docs/src/content/docs/setup/manual.md),
[Configuration](polyweb-docs/src/content/docs/setup/configuration.md),
[Dashboard tour](polyweb-docs/src/content/docs/dashboard/overview.md).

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

More: [Security](polyweb-docs/src/content/docs/reference/security.md),
[Contributing](polyweb-docs/src/content/docs/reference/contributing.md).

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
