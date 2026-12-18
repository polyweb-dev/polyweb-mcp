import { ARTIFICIAL_ANALYSIS, DSG_PAPER, EXTERNAL } from "../data.ts"
import { Arrow, Check, Heading, Kicker, Reveal } from "./ui.tsx"

/* Why a separate search layer pays off: total cost per task, and
   independent production evidence for decoupled search grounding.
   Figures are quoted from the cited sources; no visuals are taken
   from them. */

function CostEquation() {
  return (
    <div className="eq" aria-label="Cost per task equals search API cost plus answer-model token cost">
      <span className="eq-term">
        <b>Search API</b>
        <i>provider list price</i>
      </span>
      <span className="eq-op" aria-hidden>
        +
      </span>
      <span className="eq-term">
        <b>LLM tokens</b>
        <i>on the context it returns</i>
      </span>
      <span className="eq-op" aria-hidden>
        =
      </span>
      <span className="eq-term total">
        <b>Cost per task</b>
        <i>what you actually pay</i>
      </span>
    </div>
  )
}

const FINDINGS = [
  {
    num: ">98%",
    label: "lower search cost",
    body: "on an e-commerce query-understanding workload, at native-search accuracy",
  },
  {
    num: "91%",
    label: "lower search cost",
    body: "on SimpleQA, at near-native accuracy (86.1% vs 87.7%)",
  },
]

const LEVERS = [
  "Swap providers per project and per operation without touching agent code",
  "Send high-volume lookups to lean tiers and hard questions to deeper ones",
  "See provider and cost on every call, so cost per task is measured, not guessed",
]

export function Grounding() {
  return (
    <section className="section" id="grounding">
      <div className="container">
        <Reveal className="center-block">
          <Kicker>Decoupled Search Grounding</Kicker>
          <Heading
            center
            lead="Decouple search from reasoning."
            rest="Optimize the whole task, not one vendor's bill."
          />
          <p className="lede">
            When search is baked into one model vendor, you pay its price and
            take its context. Decoupled Search Grounding (DSG) puts search
            behind its own vendor-agnostic boundary. Polyweb is that boundary.
          </p>
        </Reveal>

        <div className="ground-grid">
          <Reveal className="card ground">
            <p className="product-eyebrow">Total cost per task</p>
            <h3>Search price is only part of the bill</h3>
            <CostEquation />
            <p>
              The {ARTIFICIAL_ANALYSIS.name} prices each search API by its Cost per Task: the provider's list
              price for the searches plus the answer model's tokens. Between
              providers that spread is several-fold, and cleaner context cuts
              the token side too. A decoupled layer lets you chase the lowest
              total for the quality you need, across vendors.
            </p>
            <a className="cite" href={ARTIFICIAL_ANALYSIS.url} {...EXTERNAL}>
              <span>
                <b>{ARTIFICIAL_ANALYSIS.name}</b>
                <i>Search API benchmark · Cost per Task</i>
              </span>
              <Arrow />
            </a>
          </Reveal>

          <Reveal className="card ground evidence" delay={120}>
            <p className="product-eyebrow">Independent evidence</p>
            <h3>Production research, same architecture</h3>
            <div className="findings">
              {FINDINGS.map((f) => (
                <div key={f.body} className="finding">
                  <p className="finding-num">{f.num}</p>
                  <p className="finding-label">{f.label}</p>
                  <p className="finding-body">{f.body}</p>
                </div>
              ))}
            </div>
            <p>
              Polyweb didn't start from this paper; it started from our own
              agent workloads. {DSG_PAPER.org}'s research reached the same
              boundary independently, in production, and now grounds our
              architecture and roadmap.
            </p>
            <a className="cite" href={DSG_PAPER.url} {...EXTERNAL}>
              <span>
                <b>{DSG_PAPER.title}</b>
                <i>{DSG_PAPER.org} · arXiv 2606.18947</i>
              </span>
              <Arrow />
            </a>
          </Reveal>
        </div>

        <Reveal className="card levers">
          <p className="levers-title">What decoupling buys you with Polyweb</p>
          <ul className="ticks">
            {LEVERS.map((l) => (
              <li key={l}>
                <Check /> {l}
              </li>
            ))}
          </ul>
        </Reveal>
      </div>
    </section>
  )
}
