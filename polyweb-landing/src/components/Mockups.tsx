import { useEffect, useState } from "react"

import { Check } from "./ui.tsx"

/* Small product UI panels that sit inside the feature cards. They show the
   shape of the product, so the numbers are illustrative, not quoted prices. */

export function ApiMock() {
  return (
    <div className="mock">
      <div className="mock-bar">
        <span className="dot" />
        <span className="dot" />
        <span className="dot" />
        <span className="mock-title">POST /search</span>
      </div>
      <pre className="mock-code">
        <span className="t-p">{"{"}</span>
        {"\n  "}
        <span className="t-k">"query"</span>: <span className="t-s">"solar panel prices 2026"</span>,
        {"\n  "}
        <span className="t-k">"limit"</span>: <span className="t-n">5</span>
        {"\n"}
        <span className="t-p">{"}"}</span>
      </pre>
      <div className="mock-divider">
        <span>one schema back, whoever answered</span>
      </div>
      <ul className="mock-results">
        {[
          ["Residential solar costs: 2026 guide", "energy.gov", "exa"],
          ["Average price per watt by state", "solarreviews.com", "brave"],
          ["Panel prices fall again in Q3", "pv-magazine.com", "tavily"],
        ].map(([title, host, provider]) => (
          <li key={title}>
            <div>
              <p className="r-title">{title}</p>
              <p className="r-host">{host}</p>
            </div>
            <span className="tag">{provider}</span>
          </li>
        ))}
      </ul>
    </div>
  )
}

const STRATEGIES = ["Lowest cost", "Free first", "Custom"] as const

const ORDERS: Record<(typeof STRATEGIES)[number], [string, string][]> = {
  "Lowest cost": [
    ["Keenable", "keyless"],
    ["Brave", "low"],
    ["Exa", "mid"],
    ["Tavily", "mid"],
  ],
  "Free first": [
    ["Keenable", "keyless"],
    ["Tavily", "free tier"],
    ["Brave", "low"],
    ["Exa", "mid"],
  ],
  Custom: [
    ["Exa", "pinned"],
    ["Parallel", "pinned"],
    ["Firecrawl", "pinned"],
    ["Brave", "pinned"],
  ],
}

export function RoutingMock() {
  const [strategy, setStrategy] =
    useState<(typeof STRATEGIES)[number]>("Lowest cost")

  return (
    <div className="mock">
      <div className="mock-head">
        <p className="mock-label">Search order</p>
        <span className="pill-sm">project: research-agent</span>
      </div>
      <div className="seg" role="tablist" aria-label="Routing strategy">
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
      <ol className="order" key={strategy}>
        {ORDERS[strategy].map(([name, note], i) => (
          <li key={name} style={{ animationDelay: `${i * 60}ms` }}>
            <span className="order-n">{i + 1}</span>
            <span className="order-name">{name}</span>
            <span className="order-note">{note}</span>
            {i === 0 && <span className="order-live">next call</span>}
          </li>
        ))}
      </ol>
    </div>
  )
}

const ATTEMPTS = [
  { provider: "Tavily", status: "429 rate limited", ms: "88 ms", ok: false },
  { provider: "Exa", status: "timeout", ms: "5.0 s", ok: false },
  { provider: "Brave", status: "200 · 10 results", ms: "412 ms", ok: true },
]

export function FallbackMock() {
  const [reduced] = useState(() =>
    window.matchMedia("(prefers-reduced-motion: reduce)").matches,
  )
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
        <p className="mock-label">One request, chained fallback</p>
        <span className="pill-sm">max 3 attempts</span>
      </div>
      <ol className="attempts">
        {ATTEMPTS.map((a, i) => (
          <li
            key={a.provider}
            className={`${i < step ? "shown" : ""} ${a.ok ? "ok" : "fail"}`}
          >
            <span className="att-dot" />
            <span className="att-name">{a.provider}</span>
            <span className="att-status">{a.status}</span>
            <span className="att-ms">{a.ms}</span>
          </li>
        ))}
      </ol>
      <p className={`att-result ${step >= ATTEMPTS.length ? "shown" : ""}`}>
        <Check /> Your agent got results. It never saw the two failures.
      </p>
    </div>
  )
}

const TRACES = [
  ["search", "Keenable", "312 ms", "$0.0000"],
  ["fetch", "Firecrawl", "1.2 s", "$0.0010"],
  ["search", "Brave", "401 ms", "$0.0050"],
  ["search", "Exa", "690 ms", "$0.0070"],
  ["fetch", "Tinyfish", "2.4 s", "$0.0030"],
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
            <th>Latency</th>
            <th className="num">Cost</th>
          </tr>
        </thead>
        <tbody>
          {TRACES.map(([op, provider, ms, cost], i) => (
            <tr key={i}>
              <td>
                <span className={`op op-${op}`}>{op}</span>
              </td>
              <td>{provider}</td>
              <td className="dim">{ms}</td>
              <td className="num">{cost}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}
