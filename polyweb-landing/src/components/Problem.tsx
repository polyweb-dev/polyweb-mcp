import type { ReactNode } from "react"

import { PROVIDERS } from "../data.ts"
import { Check, Heading, Reveal } from "./ui.tsx"

function ProviderTiles() {
  return (
    <div className="stat-tiles" role="img" aria-label={`${PROVIDERS.map((p) => p.name).join(", ")}, more soon`}>
      {PROVIDERS.map((p) => (
        <span key={p.name} className="stat-tile" title={p.name}>
          <img src={p.logo} alt="" width={18} height={18} aria-hidden />
        </span>
      ))}
      <span className="stat-tile more" title="More coming soon" aria-hidden>
        +
      </span>
    </div>
  )
}

function SchemaKeys() {
  return (
    <div className="stat-keys" aria-hidden>
      <span className="p">{"{"}</span>
      {["title", "url", "snippet", "score", "provider"].map((k) => (
        <span key={k} className="k">
          {k}
        </span>
      ))}
      <span className="p">{"}"}</span>
    </div>
  )
}

function Chain() {
  return (
    <div className="stat-chain" aria-hidden>
      <span className="hop busy">429</span>
      <span className="arrow" />
      <span className="hop busy">over budget</span>
      <span className="arrow" />
      <span className="hop ok">
        <Check /> 200 OK
      </span>
    </div>
  )
}

const STATS: { stat: string; unit: string; visual: ReactNode; body: ReactNode }[] = [
  {
    stat: "9",
    unit: "providers, nine APIs",
    visual: <ProviderTiles />,
    body: (
      <>
        Each is strong at something different, and each has its own schema,
        auth, pricing and rate limits.{" "}
        <b>Your agent shouldn't have to learn all of them.</b>
      </>
    ),
  },
  {
    stat: "1",
    unit: "result shape",
    visual: <SchemaKeys />,
    body: (
      <>
        Title, URL, snippet, score and the provider that answered.{" "}
        <b>The same JSON, whichever provider responds.</b>
      </>
    ),
  },
  {
    stat: "0",
    unit: "retry loops to write",
    visual: <Chain />,
    body: (
      <>
        Fallback lives in the router.{" "}
        <b>If a key is busy or a call fails, the next provider answers inside the same request.</b>
      </>
    ),
  },
]

export function Problem() {
  return (
    <section className="section problem">
      <div className="container">
        <Reveal>
          <Heading
            lead="Agents need the web."
            rest="The web comes as nine different APIs."
          />
        </Reveal>
        <div className="stat-grid">
          {STATS.map((s, i) => (
            <Reveal key={s.stat} delay={i * 100} className={`card stat s${i}`}>
              <div className="stat-top">
                <p className="stat-num">{s.stat}</p>
                <p className="stat-unit">{s.unit}</p>
              </div>
              <div className="stat-visual">{s.visual}</div>
              <p className="stat-body">{s.body}</p>
            </Reveal>
          ))}
        </div>
      </div>
    </section>
  )
}
