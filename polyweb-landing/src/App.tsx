import { useEffect, useState, type ReactNode } from "react"

import {
  ApiMock,
  CacheMock,
  FallbackMock,
  FanoutMock,
  OrderMock,
  RoutingMock,
  TraceMock,
} from "./components/Mockups.tsx"
import { Backed } from "./components/Backed.tsx"
import { Compare } from "./components/Compare.tsx"
import { Problem } from "./components/Problem.tsx"
import { ClosingCta, Developers, Faq, Footer } from "./components/Closing.tsx"
import { Contact } from "./components/Contact.tsx"
import { Grounding } from "./components/Grounding.tsx"
import { Interfaces } from "./components/Interfaces.tsx"
import { RoutingModes } from "./components/RoutingModes.tsx"
import { Scene } from "./components/Scene.tsx"
import {
  Arrow,
  Check,
  Heading,
  Kicker,
  Logo,
  Reveal,
} from "./components/ui.tsx"
import { DOCS, EXTERNAL, GITHUB, NAV, PROVIDERS } from "./data.ts"

export default function App() {
  return (
    <>
      <Nav />
      <main id="top">
        <Hero />
        <Backed />
        <Interfaces />
        <Problem />
        <Products />
        <Routing />
        <Grounding />
        <Features />
        <Compare />
        <Developers />
        <Faq />
        <ClosingCta />
        <Contact />
      </main>
      <Footer />
    </>
  )
}

/* ------------------------------------------------------------------ nav */

function Nav() {
  const [scrolled, setScrolled] = useState(false)
  const [open, setOpen] = useState(false)

  useEffect(() => {
    const onScroll = () => setScrolled(window.scrollY > 24)
    onScroll()
    window.addEventListener("scroll", onScroll, { passive: true })
    return () => window.removeEventListener("scroll", onScroll)
  }, [])

  return (
    <header className={`nav ${scrolled ? "scrolled" : ""} ${open ? "open" : ""}`}>
      <div className="nav-inner">
        <Logo />
        <nav className="nav-links" aria-label="Main">
          {NAV.map((l) => (
            <a key={l.href} href={l.href} onClick={() => setOpen(false)}>
              {l.label}
            </a>
          ))}
        </nav>
        <div className="nav-actions">
          <a className="nav-icon" href={DOCS} {...EXTERNAL} aria-label="Docs" title="Docs">
            <svg viewBox="0 0 24 24" width="18" height="18" aria-hidden>
              <path
                d="M4 5.5A2.5 2.5 0 0 1 6.5 3H20v15H6.5A2.5 2.5 0 0 0 4 20.5zM4 20.5A2.5 2.5 0 0 0 6.5 23H20v-5M8 7h8M8 11h6"
                fill="none"
                stroke="currentColor"
                strokeWidth="1.6"
                strokeLinecap="round"
                strokeLinejoin="round"
              />
            </svg>
          </a>
          <a className="nav-icon" href={GITHUB} {...EXTERNAL} aria-label="GitHub" title="GitHub">
            <svg viewBox="0 0 24 24" width="18" height="18" aria-hidden>
              <path
                fill="currentColor"
                d="M12 .5a11.5 11.5 0 0 0-3.64 22.41c.58.1.79-.25.79-.56v-2c-3.2.7-3.88-1.37-3.88-1.37-.52-1.33-1.28-1.69-1.28-1.69-1.05-.71.08-.7.08-.7 1.16.08 1.77 1.19 1.77 1.19 1.03 1.77 2.7 1.26 3.36.96.1-.75.4-1.26.73-1.55-2.55-.29-5.24-1.28-5.24-5.69 0-1.26.45-2.29 1.19-3.1-.12-.29-.52-1.46.11-3.05 0 0 .97-.31 3.17 1.18a11 11 0 0 1 5.78 0c2.2-1.49 3.17-1.18 3.17-1.18.63 1.59.23 2.76.11 3.05.74.81 1.19 1.84 1.19 3.1 0 4.42-2.69 5.39-5.26 5.68.41.36.78 1.06.78 2.14v3.17c0 .31.21.67.8.56A11.5 11.5 0 0 0 12 .5Z"
              />
            </svg>
          </a>
          <a className="btn btn-ghost btn-sm" href={GITHUB} {...EXTERNAL}>
            Get started
          </a>
          <button
            className="nav-burger"
            aria-label={open ? "Close menu" : "Open menu"}
            aria-expanded={open}
            onClick={() => setOpen((o) => !o)}
          >
            <span />
            <span />
          </button>
        </div>
      </div>
    </header>
  )
}

/* ----------------------------------------------------------------- hero */

function Hero() {
  return (
    <section className="hero">
      <Scene />
      <div className="hero-copy">
        <Reveal>
          <a className="badge" href="#contact">
            <span className="badge-dot" />
            Self-hosted (Apache-2.0) today
            <span className="badge-sep" aria-hidden />
            <span className="badge-soon">Cloud hosted coming soon</span>
            <Arrow />
          </a>
        </Reveal>
        <Reveal delay={80}>
          <h1 className="hero-title">
            Every search engine.
            <br />
            <span className="muted">One interface routes them all.</span>
          </h1>
        </Reveal>
        <Reveal delay={160}>
          <p className="hero-sub">
            Search and fetch across nine providers through one REST API, CLI
            and MCP server. Your routing rules pick the provider, and fall
            through when a key hits a rate limit, budget or timeout.
          </p>
        </Reveal>
        <Reveal delay={240} className="hero-ctas">
          <a className="btn btn-light" href={GITHUB} {...EXTERNAL}>
            Get started free
          </a>
          <a className="btn btn-ghost" href="#interfaces">
            See how it works
          </a>
        </Reveal>
        <Reveal delay={320}>
          <ul className="hero-ifaces" aria-label="Interfaces">
            {["REST API", "CLI", "MCP"].map((x) => (
              <li key={x}>
                <Check /> {x}
              </li>
            ))}
          </ul>
        </Reveal>
      </div>
      <div className="hero-providers">
        <p>
          Routes across nine providers <span className="soon">· more coming soon</span>
        </p>
        <div
          className="marquee"
          role="img"
          aria-label={PROVIDERS.map((p) => p.name).join(", ")}
        >
          <div className="marquee-track">
            {[...PROVIDERS, ...PROVIDERS].map((p, i) => (
              <img
                key={i}
                className="plogo"
                src={p.logo}
                alt=""
                title={p.name}
                width={31}
                height={31}
                aria-hidden
              />
            ))}
          </div>
        </div>
      </div>
    </section>
  )
}

/* ------------------------------------------------------------- products */

function Products() {
  return (
    <section className="section" id="products">
      <div className="container">
        <Reveal>
          <Kicker>Two products</Kicker>
          <Heading
            lead="A unified interface and a routing engine."
            rest="Use one, or let them work together."
          />
        </Reveal>
        <div className="product-grid">
          <Reveal className="card product">
            <div className="product-visual">
              <ApiMock />
            </div>
            <div className="product-copy">
              <p className="product-eyebrow">Unified interface</p>
              <h3>One integration for search and fetch</h3>
              <p>
                Two calls, <code>search</code> and <code>fetch</code>, over REST,
                the CLI or MCP. Bring your own provider keys. Results come back
                normalized, with the provider and cost attached.
              </p>
              <ul className="ticks">
                <li>
                  <Check /> REST API, <code>polyweb</code> CLI and MCP server
                </li>
                <li>
                  <Check /> Fetch any URL as clean page text
                </li>
                <li>
                  <Check /> One result shape, whichever provider answers
                </li>
              </ul>
            </div>
          </Reveal>
          <Reveal className="card product featured" delay={120}>
            <div className="product-visual">
              <OrderMock />
            </div>
            <div className="product-copy">
              <p className="product-eyebrow">
                Routing engine <span className="new">live</span>
              </p>
              <h3>Every call goes to the right provider</h3>
              <p>
                Rule-based routing today: free first, lowest cost, or your own
                order, per project and per operation. The router handles rate
                limits, budgets and failures so your agent doesn't.
              </p>
              <ul className="ticks">
                <li>
                  <Check /> Strategies per project, search and fetch apart
                </li>
                <li>
                  <Check /> Chained fallback on errors and 429s
                </li>
                <li>
                  <Check /> Budgets and rate limits per provider
                </li>
              </ul>
            </div>
          </Reveal>
        </div>
      </div>
    </section>
  )
}

/* -------------------------------------------------------------- routing */

function Row({
  title,
  body,
  visual,
  flip = false,
}: {
  title: string
  body: string
  visual: ReactNode
  flip?: boolean
}) {
  return (
    <Reveal className={`card row ${flip ? "flip" : ""}`}>
      <div className="row-visual">{visual}</div>
      <div className="row-copy">
        <h3>{title}</h3>
        <p>{body}</p>
        <a className="btn btn-light btn-sm" href={DOCS} {...EXTERNAL}>
          Read the docs
        </a>
      </div>
    </Reveal>
  )
}

function Routing() {
  return (
    <section className="section" id="routing">
      <div className="container">
        <Reveal className="center-block">
          <Kicker>Routing engine</Kicker>
          <Heading
            center
            lead="Stop choosing a search API."
            rest="Let the router choose, every call."
          />
        </Reveal>
        <div className="rows">
          <Row
            title="Pick a strategy, not a vendor"
            body="Free first spends keyless and free-tier quota before paid credits. Lowest cost follows each provider's published per-call price. Custom follows the order you drag into place. Each project sets its own, and search and fetch each keep their own order."
            visual={<RoutingMock />}
          />
          <Row
            flip
            title="Limits fall through, quietly"
            body="A spent budget, a rate-limited key or a timeout moves the request to the next provider in line. Your agent gets results, and the trace timeline keeps the full story."
            visual={<FallbackMock />}
          />
          <Row
            title="Ask several, get one answer"
            body="Fan a query out to two or more providers at once. Polyweb merges the answers with reciprocal rank fusion, drops duplicate URLs, and keeps every source that found each result. If one leg fails, the others still answer."
            visual={<FanoutMock />}
          />
          <Row
            flip
            title="Every call traced and priced"
            body="Activity shows what was sent, which provider answered, whether it came live or from cache, how long it took and what it cost. See where the money goes before the invoice does."
            visual={<TraceMock />}
          />
          <Row
            title="Repeats stay inside your tenant"
            body="Agents ask the same things again. Polyweb can answer exact repeats, fetched URLs and, with an embedding model, similar queries from a cache scoped to your account. Entries are never served to another customer, and a project can keep its own. Each query gets a freshness class, so live prices and scores always go to the provider, through its official API on your own key."
            visual={<CacheMock />}
          />
        </div>
        <RoutingModes />
      </div>
    </section>
  )
}

/* ------------------------------------------------------------- features */

const FEATURES = [
  {
    icon: "M4 6h16M4 12h10M4 18h7",
    title: "MCP for data and admin",
    body: "search, fetch and get_result for any MCP client, plus an opt-in Admin MCP with read-only guards.",
  },
  {
    icon: "M8 4l-5 8 5 8M16 4l5 8-5 8",
    title: "Plain REST",
    body: "Two endpoints, bearer auth, JSON in and out. Works from any language.",
  },
  {
    icon: "M4 6l5 5-5 5M11 18h9",
    title: "Two CLIs",
    body: "polyweb for search and fetch, polyweb-admin for projects, keys, routing and usage.",
  },
  {
    icon: "M4 19V9m6 10V5m6 14v-7m4 7H2",
    title: "Budgets and limits",
    body: "Cap spend and request rates per provider, so one runaway agent can't drain an account.",
  },
  {
    icon: "M12 3l8 4v5c0 5-3.5 8-8 9-4.5-1-8-4-8-9V7z",
    title: "Your keys stay yours",
    body: "Provider credentials are stored per project and never leave your deployment.",
  },
  {
    icon: "M4 7l8-4 8 4-8 4zm0 5l8 4 8-4M4 17l8 4 8-4",
    title: "Self-host today, Apache-2.0",
    body: "Run the whole stack with Docker Compose on your own infrastructure. Cloud hosted is coming soon.",
  },
]

function Features() {
  return (
    <section className="section">
      <div className="container">
        <div className="features-head">
          <Reveal>
            <Kicker>Built for agents</Kicker>
            <Heading lead="Everything around the call," rest="handled." />
          </Reveal>
          <Reveal delay={100}>
            <a className="btn btn-light" href={GITHUB} {...EXTERNAL}>
              Get started free
            </a>
          </Reveal>
        </div>
        <div className="feature-grid">
          {FEATURES.map((f, i) => (
            <Reveal key={f.title} delay={(i % 2) * 80} className="card feature">
              <span className="feature-icon">
                <svg viewBox="0 0 24 24" width="18" height="18" aria-hidden>
                  <path
                    d={f.icon}
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="1.5"
                    strokeLinecap="round"
                    strokeLinejoin="round"
                  />
                </svg>
              </span>
              <h3>{f.title}</h3>
              <p>{f.body}</p>
            </Reveal>
          ))}
        </div>
      </div>
    </section>
  )
}
