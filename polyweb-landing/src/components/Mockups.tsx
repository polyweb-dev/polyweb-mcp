import { useEffect, useState } from "react"

import { logoOf } from "../data.ts"
import { Check } from "./ui.tsx"

/* Small product panels that sit inside the feature cards. Each one follows a
   screen of the Polyweb dashboard (Playground, Providers, Activity, Usage →
   Cache). Numbers are illustrative. Provider rows never carry price tiers or
   failure blame: every provider here is a partner. */

function useReducedMotion(): boolean {
  const [reduced] = useState(() =>
    window.matchMedia("(prefers-reduced-motion: reduce)").matches,
  )
  return reduced
}

/** Cycle 0..count-1 every `ms`, or stay at 0 when motion is reduced. */
function useCycle(count: number, ms: number): number {
  const reduced = useReducedMotion()
  const [i, setI] = useState(0)
  useEffect(() => {
    if (reduced) return
    const id = window.setInterval(() => setI((n) => (n + 1) % count), ms)
    return () => window.clearInterval(id)
  }, [count, ms, reduced])
  return i
}

function ProviderName({ name }: { name: string }) {
  const logo = logoOf(name)
  return (
    <span className="pname">
      {logo && <img src={logo} alt="" width={16} height={16} aria-hidden />}
      {name}
    </span>
  )
}

/* ------------------------------------------------------------ playground */

const ANSWERED_BY = ["Exa", "Brave", "Tavily", "Parallel", "You.com"]

const RESULTS = [
  ["Residential solar costs: a 2026 guide", "energy.gov", "92"],
  ["Average price per watt, state by state", "solarreviews.com", "87"],
  ["Panel prices fall again in Q3", "pv-magazine.com", "81"],
]

export function ApiMock() {
  const i = useCycle(ANSWERED_BY.length, 2600)
  const provider = ANSWERED_BY[i]

  return (
    <div className="mock">
      <div className="pg-bar">
        <span className="pg-tabs" aria-hidden>
          <span className="on">Search</span>
          <span>Fetch</span>
        </span>
        <span className="pg-query">
          <svg viewBox="0 0 24 24" width="13" height="13" aria-hidden>
            <circle cx="11" cy="11" r="6.5" fill="none" stroke="currentColor" strokeWidth="2" />
            <path d="m16 16 4.5 4.5" stroke="currentColor" strokeWidth="2" strokeLinecap="round" />
          </svg>
          solar panel prices 2026
        </span>
      </div>
      <div className="pg-meta">
        <span>
          Resolved by
          <b key={provider} className="swap">
            <ProviderName name={provider} />
          </b>
        </span>
        <span>
          Source <b>Live</b>
        </span>
        <span>
          Results <b>5</b>
        </span>
      </div>
      <ul className="mock-results">
        {RESULTS.map(([title, host, score]) => (
          <li key={title}>
            <div>
              <p className="r-title">{title}</p>
              <p className="r-host">https://{host}</p>
            </div>
            <span className="r-score">{score}% match</span>
          </li>
        ))}
      </ul>
      <p className="mock-foot">Same JSON shape, whichever provider answers.</p>
    </div>
  )
}

/* ------------------------------------------------------- overview order */

export function OrderMock() {
  const lists: [string, string, string[]][] = [
    ["Search order", "Free first", ["Keenable", "Tinyfish", "Brave"]],
    ["Fetch order", "Custom", ["Firecrawl", "Exa", "Keenable"]],
  ]
  return (
    <div className="mock">
      <div className="mock-head">
        <p className="mock-label">Provider order</p>
        <span className="pill-sm">project: research-agent</span>
      </div>
      <div className="ov-lists">
        {lists.map(([label, strategy, names]) => (
          <div key={label}>
            <p className="ov-label">
              {label} <span>{strategy}</span>
            </p>
            <ol className="ov-order">
              {names.map((name, n) => (
                <li key={name}>
                  <span className="ov-n">{n + 1}</span>
                  <ProviderName name={name} />
                </li>
              ))}
            </ol>
          </div>
        ))}
      </div>
      <p className="mock-foot">Nine providers for search, eight for fetch</p>
    </div>
  )
}

/* ------------------------------------------------------ providers order */

const STRATEGIES = ["Free first", "Lowest cost", "Custom"] as const
type Strategy = (typeof STRATEGIES)[number]

const KEYLESS = new Set(["Keenable"])
const FREE_TIER = new Set(["Tinyfish"])

// The first four rows the router returns for a project with all nine
// providers turned on (src/polyweb/services/routing_order.py: order_for).
const ORDERS: Record<Strategy, string[]> = {
  "Free first": ["Keenable", "Tinyfish", "Brave", "Exa"],
  "Lowest cost": ["Keenable", "Tinyfish", "Serper", "Brave"],
  Custom: ["Exa", "Parallel", "Tavily", "Keenable"],
}

function accessOf(name: string): string {
  if (KEYLESS.has(name)) return "Keyless"
  if (FREE_TIER.has(name)) return "Free tier"
  return "Your key"
}

export function RoutingMock() {
  const [strategy, setStrategy] = useState<Strategy>("Free first")

  return (
    <div className="mock">
      <div className="mock-head">
        <p className="mock-label">Provider order</p>
        <span className="pv-ops" aria-hidden>
          <span className="on">
            Search <i>9</i>
          </span>
          <span>
            Fetch <i>8</i>
          </span>
        </span>
      </div>
      <div className="seg" role="tablist" aria-label="Order by">
        {STRATEGIES.map((s) => (
          <button
            key={s}
            role="tab"
            aria-selected={strategy === s}
            className={strategy === s ? "on" : ""}
            onClick={() => setStrategy(s)}
          >
            {s}
          </button>
        ))}
      </div>
      <ol className={`order ${strategy === "Custom" ? "custom" : ""}`} key={strategy}>
        {ORDERS[strategy].map((name, i) => (
          <li key={name} style={{ animationDelay: `${i * 60}ms` }}>
            {strategy === "Custom" && <span className="grip" aria-hidden />}
            <span className="order-n">{i + 1}</span>
            <span className="order-name">
              <ProviderName name={name} />
            </span>
            <span className="order-note">{accessOf(name)}</span>
            {i === 0 ? (
              <span className="order-live">next call</span>
            ) : (
              <span className="health" title="Healthy">
                <span className="health-dot" /> Healthy
              </span>
            )}
          </li>
        ))}
      </ol>
    </div>
  )
}

/* -------------------------------------------------------------- fallback */

// Every detour here is a limit the project set or bought, not a provider
// outage: a budget cap Polyweb enforces, then the key's own rate limit.
const ATTEMPTS = [
  { provider: "Exa", status: "budget cap · skipped", ms: "0 ms", kind: "skip" },
  { provider: "Tavily", status: "429 · key rate limit", ms: "88 ms", kind: "skip" },
  { provider: "Brave", status: "200 · 10 results", ms: "412 ms", kind: "ok" },
]

export function FallbackMock() {
  const reduced = useReducedMotion()
  const [step, setStep] = useState(reduced ? ATTEMPTS.length : 0)

  useEffect(() => {
    if (reduced) return
    const id = window.setInterval(
      () => setStep((s) => (s >= ATTEMPTS.length + 2 ? 0 : s + 1)),
      900,
    )
    return () => window.clearInterval(id)
  }, [reduced])

  return (
    <div className="mock">
      <div className="mock-head">
        <p className="mock-label">Trace · timeline</p>
        <span className="pill-sm">Fallback: allowed</span>
      </div>
      <ol className="attempts">
        {ATTEMPTS.map((a, i) => (
          <li key={a.provider} className={`${i < step ? "shown" : ""} ${a.kind}`}>
            <span className="att-dot" />
            <span className="att-name">
              <ProviderName name={a.provider} />
            </span>
            <span className="att-status">{a.status}</span>
            <span className="att-ms">{a.ms}</span>
          </li>
        ))}
      </ol>
      <p className={`att-result ${step >= ATTEMPTS.length ? "shown" : ""}`}>
        <Check /> One request, 10 results. Your agent never saw the detour.
      </p>
    </div>
  )
}

/* -------------------------------------------------------------- activity */

const TRACES: [string, string, string, string][] = [
  ["search", "Keenable", "Live", "318 ms"],
  ["fetch", "Firecrawl", "Live", "1.1 s"],
  ["search", "Exa", "Cached · exact", "2 ms"],
  ["search", "Brave", "Live", "402 ms"],
  ["fetch", "Exa", "Cached · URL", "1 ms"],
]

export function TraceMock() {
  return (
    <div className="mock">
      <div className="mock-head">
        <p className="mock-label">Activity</p>
        <span className="pill-sm">last 5 calls</span>
      </div>
      <table className="trace">
        <thead>
          <tr>
            <th>Op</th>
            <th>Provider</th>
            <th>Source</th>
            <th className="num">Latency</th>
          </tr>
        </thead>
        <tbody>
          {TRACES.map(([op, provider, source, ms], i) => (
            <tr key={i}>
              <td>
                <span className={`op op-${op}`}>{op}</span>
              </td>
              <td>
                <ProviderName name={provider} />
              </td>
              <td className={source === "Live" ? "dim" : "cached"}>{source}</td>
              <td className={`num ${source === "Live" ? "" : "cached"}`}>{ms}</td>
            </tr>
          ))}
        </tbody>
      </table>
      <p className="mock-foot saved">
        <span className="spark" aria-hidden />
        <span>
          Cache saved <b>$4.12</b> in 7 days · 612 provider calls avoided
        </span>
      </p>
    </div>
  )
}

/* ----------------------------------------------------------------- cache */

const TIERS: [string, number][] = [
  ["Live", 58],
  ["Exact", 24],
  ["Semantic", 11],
  ["URL", 7],
]

export function CacheMock() {
  return (
    <div className="mock">
      <div className="mock-head">
        <p className="mock-label">Cache performance</p>
        <span className="pv-ops" aria-hidden>
          <span>24h</span>
          <span className="on">7d</span>
          <span>30d</span>
        </span>
      </div>
      <div className="kpis">
        <div>
          <p>Hit rate</p>
          <b>42%</b>
        </div>
        <div>
          <p>Est. savings</p>
          <b className="teal">$4.12</b>
        </div>
        <div>
          <p>Cache speed</p>
          <b>140× faster</b>
        </div>
      </div>
      <p className="ov-label">Retrieval tiers</p>
      <ul className="tiers">
        {TIERS.map(([tier, pct]) => (
          <li key={tier} className={tier === "Live" ? "live" : ""}>
            <span>{tier}</span>
            <span className="bar">
              <span style={{ width: `${pct}%` }} />
            </span>
            <span className="pct">{pct}%</span>
          </li>
        ))}
      </ul>
      <p className="cache-scope">
        <svg viewBox="0 0 24 24" width="13" height="13" aria-hidden>
          <path d="M12 3l8 4v5c0 5-3.5 8-8 9-4.5-1-8-4-8-9V7z" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinejoin="round" />
        </svg>
        Scope: your account only · never shared across customers
      </p>
    </div>
  )
}

/* ---------------------------------------------------------------- fanout */

const LEGS: [string, number][] = [
  ["Exa", 5],
  ["Tavily", 5],
  ["Brave", 5],
]

// Illustrative fused list: one row per unique URL, with every provider
// that returned it. Ranked by fused score, then by number of sources.
const FUSED: [string, string, string[]][] = [
  ["EU AI Act: guidance for general-purpose AI", "digital-strategy.ec.europa.eu", ["Exa", "Tavily", "Brave"]],
  ["Code of practice for GPAI providers", "artificialintelligenceact.eu", ["Exa", "Tavily"]],
  ["What the AI Act means for deployers", "iapp.org", ["Brave", "Tavily"]],
  ["AI Office publishes new Q&A", "euractiv.com", ["Exa"]],
]

export function FanoutMock() {
  return (
    <div className="mock">
      <div className="mock-head">
        <p className="mock-label">Fanout · RRF merge</p>
        <span className="pill-sm">mode: fanout</span>
      </div>
      <div className="legs">
        {LEGS.map(([name, n]) => (
          <span key={name} className="leg">
            <ProviderName name={name} />
            <i>{n}</i>
          </span>
        ))}
      </div>
      <p className="ov-label fused-label">One merged list</p>
      <ol className="fused">
        {FUSED.map(([title, host, sources], i) => (
          <li key={title}>
            <span className="ov-n">{i + 1}</span>
            <div>
              <p className="r-title">{title}</p>
              <p className="r-host">{host}</p>
            </div>
            <span className="srcs" title={sources.join(", ")}>
              {sources.map((s) => (
                <img key={s} src={logoOf(s)} alt="" width={14} height={14} aria-hidden />
              ))}
            </span>
          </li>
        ))}
      </ol>
      <p className="mock-foot">15 results in, duplicates merged by URL, every source kept.</p>
    </div>
  )
}
