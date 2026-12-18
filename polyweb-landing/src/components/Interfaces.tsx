import type { ReactNode } from "react"

import { DOCS, EXTERNAL } from "../data.ts"
import { Heading, Kicker, Reveal } from "./ui.tsx"

/* Three first-class ways in: REST API, CLI and MCP. All three share one
   project key, one router and one trace log. */

type Surface = {
  name: string
  tag: string
  icon: string
  body: ReactNode
  lines: [string, string][]
  extras: string[]
}

const SURFACES: Surface[] = [
  {
    name: "REST API",
    tag: "for your code",
    icon: "M8 4l-5 8 5 8M16 4l5 8-5 8",
    body: (
      <>
        Plain JSON over HTTP with a bearer project key. Works from any
        language, any runtime.
      </>
    ),
    lines: [
      ["POST", "/search"],
      ["POST", "/fetch"],
      ["GET", "/results/{request_id}"],
    ],
    extras: ["/budget", "/providers/health"],
  },
  {
    name: "CLI",
    tag: "for your terminal",
    icon: "M4 6l5 5-5 5M11 18h9",
    body: (
      <>
        <code>polyweb</code> searches and fetches. <code>polyweb-admin</code>{" "}
        runs projects, keys, routing, traces and usage. Text in a terminal,
        JSON when piped.
      </>
    ),
    lines: [
      ["$", "polyweb search \"…\""],
      ["$", "polyweb fetch <url>"],
      ["$", "polyweb-admin projects list"],
    ],
    extras: ["profiles", "JSON when piped"],
  },
  {
    name: "MCP",
    tag: "for your agents",
    icon: "M4 6h16M4 12h10M4 18h7",
    body: (
      <>
        Point Claude, Cursor or any MCP client at one URL. The opt-in Admin
        MCP lets an agent run the control plane too, with read-only and
        no-destructive guards.
      </>
    ),
    lines: [
      ["tool", "search"],
      ["tool", "fetch"],
      ["tool", "get_result"],
    ],
    extras: ["Admin MCP · opt-in"],
  },
]

export function Interfaces() {
  return (
    <section className="section interfaces" id="interfaces">
      <div className="container">
        <Reveal className="center-block">
          <Kicker>One interface, three ways in</Kicker>
          <Heading
            center
            lead="REST API, CLI and MCP."
            rest="Same key, same router, same traces."
          />
          <p className="lede">
            Every surface calls the same search and fetch across nine providers,
            follows the same routing rules and lands in the same Activity log.
            Pick the one that fits the job, or use all three.
          </p>
        </Reveal>
        <div className="iface-grid">
          {SURFACES.map((s, i) => (
            <Reveal key={s.name} delay={i * 90} className="card iface">
              <div className="iface-head">
                <span className="feature-icon">
                  <svg viewBox="0 0 24 24" width="18" height="18" aria-hidden>
                    <path
                      d={s.icon}
                      fill="none"
                      stroke="currentColor"
                      strokeWidth="1.5"
                      strokeLinecap="round"
                      strokeLinejoin="round"
                    />
                  </svg>
                </span>
                <span className="iface-tag">{s.tag}</span>
              </div>
              <h3>{s.name}</h3>
              <p className="iface-body">{s.body}</p>
              <ul className="iface-lines" aria-label={`${s.name} examples`}>
                {s.lines.map(([k, v]) => (
                  <li key={v}>
                    <span className="k">{k}</span>
                    <span className="v">{v}</span>
                  </li>
                ))}
              </ul>
              <p className="iface-extras">
                {s.extras.map((x) => (
                  <span key={x}>{x}</span>
                ))}
              </p>
            </Reveal>
          ))}
        </div>
        <Reveal className="iface-foot">
          <span>9 providers</span>
          <span aria-hidden>·</span>
          <span>1 project key</span>
          <span aria-hidden>·</span>
          <span>1 result shape</span>
          <a href={DOCS} {...EXTERNAL}>
            Read the docs
          </a>
        </Reveal>
      </div>
    </section>
  )
}
