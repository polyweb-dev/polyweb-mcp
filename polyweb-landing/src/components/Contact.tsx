import { useEffect, useRef, useState, type FormEvent } from "react"

import {
  CONTACT_FORM,
  CONTACT_TOPICS,
  EXTERNAL,
  GITHUB,
  type ContactField,
  type ContactTopic,
} from "../data.ts"
import { Arrow, Check, Heading, Kicker, Reveal } from "./ui.tsx"

/* A Polyweb-styled form that posts straight to a Google Form through a
   hidden iframe, so the page needs no backend. Config lives in
   CONTACT_FORM (src/data.ts). */

type Status = "idle" | "sending" | "sent" | "offline"

const SINK = "polyweb-contact-sink"

/** Google only gets the post once the URL and the key fields are set. */
const CONFIGURED =
  CONTACT_FORM.actionUrl.trim() !== "" &&
  CONTACT_FORM.fields.email.trim() !== "" &&
  CONTACT_FORM.fields.message.trim() !== ""

/** The input name for a field: its Google entry key, or a plain local name. */
function nameOf(field: ContactField): string {
  return CONTACT_FORM.fields[field] || field
}

const LANES: { topic: ContactTopic; title: string; body: string }[] = [
  {
    topic: "Cloud hosted early access",
    title: "Cloud hosted early access",
    body: "We run Polyweb for you: same REST API, CLI and MCP, no servers to keep. Tell us about your workload and we'll reach out as seats open.",
  },
  {
    topic: "Provider / commercial inquiry",
    title: "Providers and partners",
    body: "Run a search or fetch API? Polyweb calls official APIs with each customer's own key. Let's talk about integrations and commercial terms.",
  },
]

function mailtoFor(form: HTMLFormElement): string {
  const data = new FormData(form)
  const read = (f: ContactField) => String(data.get(nameOf(f)) ?? "")
  const subject = `Polyweb: ${read("topic")}`
  const body = [
    read("message"),
    "",
    `Name: ${read("name")}`,
    `Company: ${read("company")}`,
    `LinkedIn: ${read("linkedin")}`,
    `Reply to: ${read("email")}`,
  ].join("\n")
  return `mailto:${CONTACT_FORM.fallbackEmail}?subject=${encodeURIComponent(subject)}&body=${encodeURIComponent(body)}`
}

export function Contact() {
  const [topic, setTopic] = useState<ContactTopic>(CONTACT_TOPICS[0])
  const [status, setStatus] = useState<Status>("idle")
  const [mailto, setMailto] = useState("")
  const timer = useRef<number | undefined>(undefined)

  useEffect(() => () => window.clearTimeout(timer.current), [])

  const onSubmit = (e: FormEvent<HTMLFormElement>) => {
    if (!CONFIGURED) {
      e.preventDefault()
      if (CONTACT_FORM.fallbackEmail) setMailto(mailtoFor(e.currentTarget))
      setStatus("offline")
      return
    }
    // The browser posts the form into the hidden iframe. Google's reply
    // can't be read cross-origin, so the iframe load (or a short timeout,
    // if the frame is blocked from rendering) marks it sent.
    setStatus("sending")
    timer.current = window.setTimeout(() => setStatus("sent"), 4000)
  }

  const onSinkLoad = () => {
    if (status !== "sending") return
    window.clearTimeout(timer.current)
    setStatus("sent")
  }

  return (
    <section className="section contact-section" id="contact">
      <div className="container contact">
        <Reveal className="contact-copy">
          <Kicker>Get in touch</Kicker>
          <Heading lead="Cloud hosted is on the way." rest="Get in early." />
          <p className="lede">
            Polyweb is free to self-host today under Apache-2.0. A managed
            cloud is next. Join the early-access list, or reach out about
            provider partnerships.
          </p>
          <div className="lanes">
            {LANES.map((l) => (
              <button
                key={l.topic}
                type="button"
                className={`lane ${topic === l.topic ? "on" : ""}`}
                aria-pressed={topic === l.topic}
                onClick={() => setTopic(l.topic)}
              >
                <span className="lane-title">
                  {l.title} <Arrow />
                </span>
                <span className="lane-body">{l.body}</span>
              </button>
            ))}
          </div>
        </Reveal>
        <Reveal delay={120} className="card contact-card">
          {(status === "sent" || status === "offline") && (
            <ContactDone status={status} mailto={mailto} onReset={() => setStatus("idle")} />
          )}
          {/* Kept mounted while the note shows, so "Back" keeps what was typed. */}
          <ContactForm
            hidden={status === "sent" || status === "offline"}
            topic={topic}
            setTopic={setTopic}
            sending={status === "sending"}
            onSubmit={onSubmit}
          />
          {CONFIGURED && (
            <iframe name={SINK} title="Form delivery" className="contact-sink" onLoad={onSinkLoad} />
          )}
        </Reveal>
      </div>
    </section>
  )
}

function ContactForm({
  hidden,
  topic,
  setTopic,
  sending,
  onSubmit,
}: {
  hidden: boolean
  topic: ContactTopic
  setTopic: (t: ContactTopic) => void
  sending: boolean
  onSubmit: (e: FormEvent<HTMLFormElement>) => void
}) {
  return (
    <form
      className="contact-form"
      hidden={hidden}
      action={CONFIGURED ? CONTACT_FORM.actionUrl : undefined}
      method="POST"
      target={CONFIGURED ? SINK : undefined}
      onSubmit={onSubmit}
    >
      <fieldset className="topic-seg">
        <legend>I'm interested in</legend>
        {CONTACT_TOPICS.map((t) => (
          <label key={t} className={topic === t ? "on" : ""}>
            <input
              type="radio"
              name={nameOf("topic")}
              value={t}
              checked={topic === t}
              onChange={() => setTopic(t)}
            />
            {t}
          </label>
        ))}
      </fieldset>
      <div className="field-row">
        <Field label="Name" name={nameOf("name")} autoComplete="name" />
        <Field label="Work email" name={nameOf("email")} type="email" autoComplete="email" required />
      </div>
      <div className="field-row">
        <Field label="Company" name={nameOf("company")} autoComplete="organization" optional />
        <Field label="LinkedIn" name={nameOf("linkedin")} autoComplete="url" placeholder="linkedin.com/in/…" optional />
      </div>
      <label className="field">
        <span>What are you building?</span>
        <textarea
          name={nameOf("message")}
          rows={4}
          required
          placeholder="Workload, expected volume, providers you use today…"
        />
      </label>
      <div className="contact-actions">
        <button className="btn btn-light" type="submit" disabled={sending}>
          {sending ? "Sending…" : "Send"}
        </button>
        <p className="contact-fine">We only use this to reply. No newsletter, no tracking.</p>
      </div>
    </form>
  )
}

function Field({
  label,
  name,
  type = "text",
  autoComplete,
  placeholder,
  required = false,
  optional = false,
}: {
  label: string
  name: string
  type?: string
  autoComplete?: string
  placeholder?: string
  required?: boolean
  optional?: boolean
}) {
  return (
    <label className="field">
      <span>
        {label} {optional && <em>optional</em>}
      </span>
      <input name={name} type={type} autoComplete={autoComplete} placeholder={placeholder} required={required} />
    </label>
  )
}

function ContactDone({
  status,
  mailto,
  onReset,
}: {
  status: "sent" | "offline"
  mailto: string
  onReset: () => void
}) {
  const sent = status === "sent"
  return (
    <div className="contact-done" role="status">
      <span className="done-icon">
        <Check />
      </span>
      <h3>{sent ? "Thanks, we'll be in touch." : "Thanks! One more step."}</h3>
      {sent ? (
        <p>Your note reached us. Expect a reply from a human, usually within a few days.</p>
      ) : (
        <p>
          Our early-access inbox isn't connected yet, so nothing was sent. Reach
          us on GitHub in the meantime{mailto ? ", or send the same note by email" : ""}.
        </p>
      )}
      <div className="contact-actions">
        {!sent && (
          <a className="btn btn-light btn-sm" href={`${GITHUB}/issues/new`} {...EXTERNAL}>
            Open a GitHub issue
          </a>
        )}
        {!sent && mailto && (
          <a className="btn btn-ghost btn-sm" href={mailto}>
            Send by email
          </a>
        )}
        <button className="btn btn-ghost btn-sm" type="button" onClick={onReset}>
          Back to the form
        </button>
      </div>
    </div>
  )
}
