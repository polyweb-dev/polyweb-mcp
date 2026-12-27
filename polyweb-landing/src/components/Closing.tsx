import { useState } from "react"

import { DOCS, EXTERNAL, GITHUB } from "../data.ts"
import { Heading, Kicker, Logo, Reveal } from "./ui.tsx"

/* ----------------------------------------------------------- developers */

const SNIPPETS = {
  MCP: `{
  "mcpServers": {
    "polyweb": {
      "type": "streamable-http",
      "url": "http://127.0.0.1:8000/mcp",
      "headers": { "Authorization": "Bearer $POLYWEB_KEY" }
    }
  }
}`,
  REST: `curl -X POST http://127.0.0.1:8001/search \\
  -H "Authorization: Bearer $POLYWEB_KEY" \\
  -H "Content-Type: application/json" \\
  -d '{"query": "solar panel prices", "limit": 5}'`,
  CLI: `# Search and fetch with a project key
export POLYWEB_API_URL="http://127.0.0.1:8001"
export POLYWEB_API_KEY="fs_live_REPLACE_ME"
uv run polyweb search "solar panel prices" --limit 5
uv run polyweb fetch https://example.com/article --raw

# Run the control plane with polyweb-admin
uv run polyweb-admin auth login --email you@example.com
uv run polyweb-admin bindings routing-set $PROJECT search --strategy free_first`,
  Routing: `{
  "query": "latest EU AI Act guidance",
  "routing": {
    "mode": "prefer",
    "providers": ["keenable", "exa"],
    "allow_fallback": true
  },
  "cache_mode": "auto"
}`,
} as const

type Tab = keyof typeof SNIPPETS

export function Developers() {
  const [tab, setTab] = useState<Tab>("MCP")
  const [copied, setCopied] = useState(false)

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(SNIPPETS[tab])
      setCopied(true)
      window.setTimeout(() => setCopied(false), 1400)
    } catch {
      /* clipboard can be blocked; nothing to do */
    }
  }

  return (
    <section className="section" id="developers">
      <div className="container dev">
        <Reveal className="dev-copy">
          <Kicker>Developers</Kicker>
          <Heading lead="Five minutes to your first route." />
          <p className="lede">
            Create a project, add the provider keys you already have, and copy
            one API key into your agent, script or terminal. Routing works from
            the first call. Tune it per request when you need to.
          </p>
          <ol className="steps">
            <li>
              <span>1</span> Add provider keys to a project
            </li>
            <li>
              <span>2</span> Pick a routing strategy
            </li>
            <li>
              <span>3</span> Connect over REST, the CLI or MCP
            </li>
          </ol>
        </Reveal>
        <Reveal delay={120} className="card code-card">
          <div className="code-tabs" role="tablist" aria-label="Code examples">
            {(Object.keys(SNIPPETS) as Tab[]).map((t) => (
              <button
                key={t}
                role="tab"
                aria-selected={tab === t}
                className={tab === t ? "on" : ""}
                onClick={() => setTab(t)}
              >
                {t}
              </button>
            ))}
            <button className="copy" onClick={copy}>
              {copied ? "Copied" : "Copy"}
            </button>
          </div>
          <pre className="code">
            <code>{SNIPPETS[tab]}</code>
          </pre>
        </Reveal>
      </div>
    </section>
  )
}

/* ------------------------------------------------------------------ faq */

const FAQS = [
  {
    q: "Which providers does Polyweb support?",
    a: "Brave, Exa, Firecrawl, Keenable, Parallel, ScrapeCreators, Serper, Tavily, Tinyfish and You.com. All of them do search, and all but Brave also do page fetch. More providers are coming soon.",
  },
  {
    q: "Do I need a key for every provider?",
    a: "No. Add keys only for the providers you want to use. Keenable works without a key, so you can make your first search with no keys at all.",
  },
  {
    q: "How does the router decide where a call goes?",
    a: "Each project has a strategy for search and one for fetch: free first, lowest cost, or a custom order. The router skips providers that are over budget or rate limited, tries degraded ones later, and falls through to the next one if a call fails.",
  },
  {
    q: "What's the difference between rule-based and smart routing?",
    a: "Rule-based routing is live today: you pick free first, lowest cost or a custom order per project and per operation, and the router falls back on 429s, budgets and timeouts or fans out and merges with RRF. Smart routing is coming soon: it will read each query's intent and pick the provider for quality, latency and cost, inside the rules you set. It isn't shipped yet.",
  },
  {
    q: "Does Polyweb cache results?",
    a: "Yes, and it is scoped per tenant. Cached results belong to the account that made the call and are never served to another customer. Inside an account, each project can share the cache, keep its own, or read shared entries while writing privately. Each query gets a freshness category, so real-time topics always go live, and cache_mode set to live or cached overrides it per request. Live calls always go through the provider's official API on your own key.",
  },
  {
    q: "Can I force a specific provider?",
    a: "Yes. Set routing.mode to require with the provider name, or use prefer to try your picks first and fall back to the project order.",
  },
  {
    q: "Does it work with Claude, Cursor and other agents?",
    a: "Yes. Polyweb ships an MCP server with search, fetch and get_result tools over streamable HTTP, so any MCP client can use it with a project API key. An opt-in Admin MCP lets an agent manage projects, keys and routing, with read-only and no-destructive modes.",
  },
  {
    q: "Is there a CLI?",
    a: "Two. polyweb runs search and fetch with a project key, and polyweb-admin manages projects, API keys, vault credentials, providers, routing, traces and usage. Both print readable text in a terminal and JSON when piped.",
  },
  {
    q: "I run a search or fetch API. How does Polyweb work with providers?",
    a: "Polyweb calls your official API with the customer's own key, so every call runs on their account with you, under your terms and pricing. It doesn't scrape or resell results, and cached answers stay inside the customer's own account. If you'd like to talk about an integration or commercial terms, use the contact form below and we'll reach out.",
  },
  {
    q: "Is it open source? Is there a hosted version?",
    a: "Polyweb is open source under Apache-2.0, and you can self-host the full stack today with Docker Compose, paying providers directly with your own keys. Cloud hosted is coming soon; join the early-access list below.",
  },
]

export function Faq() {
  const [open, setOpen] = useState<number | null>(0)

  return (
    <section className="section" id="faq">
      <div className="container faq">
        <Reveal className="faq-head">
          <Kicker>FAQ</Kicker>
          <Heading lead="You have questions." rest="We have answers." />
          <p className="lede">
            Something else? <a href={`${GITHUB}/issues`} {...EXTERNAL}>Open an issue</a> and
            we'll get back to you.
          </p>
        </Reveal>
        <div className="faq-list">
          {FAQS.map((f, i) => {
            const isOpen = open === i
            return (
              <Reveal key={f.q} delay={i * 50} className={`faq-item ${isOpen ? "open" : ""}`}>
                <button
                  aria-expanded={isOpen}
                  aria-controls={`faq-${i}`}
                  onClick={() => setOpen(isOpen ? null : i)}
                >
                  {f.q}
                  <span className="faq-plus" aria-hidden />
                </button>
                <div className="faq-a" id={`faq-${i}`} role="region">
                  <div>
                    <p>{f.a}</p>
                  </div>
                </div>
              </Reveal>
            )
          })}
        </div>
      </div>
    </section>
  )
}

/* ------------------------------------------------------------------ cta */

export function ClosingCta() {
  return (
    <section className="cta-wrap">
      <div className="container">
        <Reveal className="cta">
          <div className="cta-copy">
            <h2 className="heading center">
              Your agent asks once.
              <br />
              <span className="muted">Polyweb finds the way.</span>
            </h2>
            <p className="lede">
              Free to self-host today. Bring your own keys and route your first
              search in minutes. Want us to run it?{" "}
              <a href="#contact">Join cloud early access</a>.
            </p>
            <div className="hero-ctas">
              <a className="btn btn-light" href={GITHUB} {...EXTERNAL}>
                Get started free
              </a>
              <a className="btn btn-ghost" href={DOCS} {...EXTERNAL}>
                Read the docs
              </a>
            </div>
          </div>
        </Reveal>
      </div>
    </section>
  )
}

/* --------------------------------------------------------------- footer */

export function Footer() {
  return (
    <footer className="footer">
      <div className="container footer-inner">
        <div className="footer-brand">
          <Logo />
          <p>
            One interface for web search and fetch, over REST, CLI and MCP,
            with a router that picks the right provider.
          </p>
        </div>
        <div className="footer-cols">
          <div>
            <p className="footer-h">Product</p>
            <a href="#interfaces">REST, CLI and MCP</a>
            <a href="#routing">Routing engine</a>
            <a href="#grounding">Search grounding</a>
            <a href="#developers">Developers</a>
            <a href="#faq">FAQ</a>
          </div>
          <div>
            <p className="footer-h">Resources</p>
            <a href={DOCS} {...EXTERNAL}>Docs</a>
            <a href={GITHUB} {...EXTERNAL}>GitHub</a>
            <a href={`${GITHUB}/issues`} {...EXTERNAL}>Issues</a>
          </div>
          <div>
            <p className="footer-h">Company</p>
            <a href="#contact">Cloud early access</a>
            <a href="#contact">Provider inquiries</a>
          </div>
        </div>
      </div>
      <div className="container footer-base">
        <span>© {new Date().getFullYear()} Polyweb</span>
        <span>Self-hosted (Apache-2.0) today · Cloud hosted coming soon</span>
      </div>
    </footer>
  )
}
