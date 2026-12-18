import { Check, Reveal } from "./ui.tsx"

/* What the router does today, and what comes next. Smart routing is not
   shipped: keep it labelled "Coming soon" and phrased as intent. */

const LIVE = [
  "Free first, lowest cost, or your own drag-and-drop order",
  "Set per project and per operation: search and fetch apart",
  "Automatic fallback on 429s, spent budgets and timeouts",
  "Multi-provider fanout with RRF merge and URL dedupe",
]

const NEXT = [
  "Reads each query's intent: fresh news, deep research, a quick fact",
  "Picks the provider per query for quality, latency and cost",
  "Stays inside your rules, budgets and fallback chain",
]

export function RoutingModes() {
  return (
    <Reveal className="modes">
      <div className="mode live">
        <p className="mode-head">
          <span className="mode-name">Rule-based routing</span>
          <span className="state on">
            <span className="state-dot" /> Live today
          </span>
        </p>
        <p className="mode-lede">You set the rules. The router follows them on every call.</p>
        <ul className="ticks">
          {LIVE.map((l) => (
            <li key={l}>
              <Check /> {l}
            </li>
          ))}
        </ul>
      </div>
      <div className="mode next">
        <p className="mode-head">
          <span className="mode-name">Smart routing</span>
          <span className="state soon-pill">Coming soon</span>
        </p>
        <p className="mode-lede">
          Query- and intent-aware routing that picks the right provider for
          each query, so you don't have to.
        </p>
        <ul className="plan">
          {NEXT.map((l) => (
            <li key={l}>
              <span className="plan-dot" aria-hidden /> {l}
            </li>
          ))}
        </ul>
      </div>
    </Reveal>
  )
}
