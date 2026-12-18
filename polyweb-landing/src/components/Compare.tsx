import { Check, Cross, Heading, Kicker, Reveal } from "./ui.tsx"

/* -------------------------------------------------------------- compare */

const DIY = [
  "Nine SDKs, nine result formats",
  "A separate integration for code, terminal and agents",
  "Retry and fallback code in every agent",
  "One provider down means your agent is down",
  "Costs scattered across nine dashboards",
  "Paying again for the same query",
  "Rate limits found in production",
  "Switching providers means a rewrite",
]

const OURS = [
  "One schema for every provider",
  "One key across REST API, CLI and MCP",
  "Fallback handled by the router",
  "Outages routed around automatically",
  "Every call traced with its cost",
  "Repeats served from your own tenant cache",
  "Budgets and limits enforced up front",
  "Switch providers with a setting",
]

export function Compare() {
  return (
    <section className="section">
      <div className="container">
        <Reveal className="center-block">
          <Kicker>Why Polyweb</Kicker>
          <Heading
            center
            lead="Wiring providers yourself works."
            rest="Until the second one."
          />
        </Reveal>
        <Reveal className="compare">
          <div className="compare-col">
            <p className="compare-title">Doing it yourself</p>
            <ul>
              {DIY.map((d) => (
                <li key={d}>
                  <Cross /> {d}
                </li>
              ))}
            </ul>
          </div>
          <div className="compare-col ours">
            <p className="compare-title">
              <img src="/favicon.png" alt="" width={18} height={18} /> Polyweb
            </p>
            <ul>
              {OURS.map((d) => (
                <li key={d}>
                  <Check /> {d}
                </li>
              ))}
            </ul>
          </div>
        </Reveal>
      </div>
    </section>
  )
}

