import brave from "./assets/providers/brave.webp"
import exa from "./assets/providers/exa.webp"
import firecrawl from "./assets/providers/firecrawl.webp"
import keenable from "./assets/providers/keenable.webp"
import parallel from "./assets/providers/parallel.webp"
import scrapecreators from "./assets/providers/scrapecreators.webp"
import serper from "./assets/providers/serper.webp"
import tavily from "./assets/providers/tavily.webp"
import tinyfish from "./assets/providers/tinyfish.webp"
import youcom from "./assets/providers/youcom.webp"

export const GITHUB = "https://github.com/polyweb-dev/polyweb-mcp"
export const DOCS = "https://docs.polyweb.dev"

/** Spread on links to other sites so they open in a new tab. */
export const EXTERNAL = { target: "_blank", rel: "noopener noreferrer" } as const

// Capabilities follow PROVIDER_SUPPORT_MASKS in
// src/polyweb/configuration/provider_config.py: every provider does search
// and fetch except Brave, which is search only. Keenable works without a key.
export const PROVIDERS = [
  { name: "Brave", logo: brave },
  { name: "Exa", logo: exa },
  { name: "Firecrawl", logo: firecrawl },
  { name: "Keenable", logo: keenable },
  { name: "Parallel", logo: parallel },
  { name: "ScrapeCreators", logo: scrapecreators },
  { name: "Serper", logo: serper },
  { name: "Tavily", logo: tavily },
  { name: "Tinyfish", logo: tinyfish },
  { name: "You.com", logo: youcom },
]

/** Logo for a provider name used in the product mockups. */
export function logoOf(name: string): string | undefined {
  return PROVIDERS.find((p) => p.name === name)?.logo
}

export const NAV = [
  { href: "#interfaces", label: "Interfaces" },
  { href: "#routing", label: "Routing" },
  { href: "#grounding", label: "Grounding" },
  { href: "#developers", label: "Developers" },
  { href: "#faq", label: "FAQ" },
  { href: "#contact", label: "Contact" },
]

/* ------------------------------------------------------------- research */

/** Independent production research the grounding section cites. */
export const DSG_PAPER = {
  title:
    "Decoupling Search from Reasoning: A Vendor-Agnostic Grounding Architecture for LLM Agents",
  org: "DoorDash Engineering",
  url: "https://arxiv.org/abs/2606.18947",
} as const

export const ARTIFICIAL_ANALYSIS = {
  name: "Artificial Analysis Search Index",
  url: "https://artificialanalysis.ai/agents/search-api",
} as const

/* -------------------------------------------------------- contact form */

/**
 * Early-access and provider contact form, posted to a Google Form with a
 * custom (Polyweb-styled) UI. Nothing here needs a backend.
 *
 * To connect your Google Form:
 * 1. Create a Form with the fields below (short answer for name, email,
 *    company and linkedin; multiple choice for topic, with the exact option
 *    labels from CONTACT_TOPICS; paragraph for message).
 * 2. Open the Form, choose "Get pre-filled link", fill every field, and copy
 *    the link. Each field shows up in it as `entry.<number>=...`.
 * 3. Paste those keys below (for example "entry.1234567890"), and set
 *    `actionUrl` to the form's response URL:
 *    https://docs.google.com/forms/d/e/<FORM_ID>/formResponse
 *
 * The form submits to Google only once `actionUrl` and the `email` and
 * `message` keys are filled in. Until then it still works: it shows an
 * inline note pointing to GitHub Issues (and to `fallbackEmail`, when set)
 * instead of submitting anywhere.
 */
export const CONTACT_FORM: {
  actionUrl: string
  fields: Record<ContactField, string>
  fallbackEmail: string
} = {
  actionUrl:
    "https://docs.google.com/forms/d/e/1FAIpQLSfNE0ZvC20FhfHXZftygWLNU0gj10a5yvarVCmlokXdRzz3oQ/formResponse",
  fields: {
    name: "entry.1678375996",
    email: "entry.1433538806",
    company: "entry.893021081",
    linkedin: "entry.199234435",
    topic: "entry.1670141804",
    message: "entry.1633981860",
  },
  /** Optional address for the unconfigured fallback, e.g. "hello@example.com". */
  fallbackEmail: "",
}

export type ContactField = "name" | "email" | "company" | "linkedin" | "topic" | "message"

export const CONTACT_TOPICS = [
  "Cloud hosted early access",
  "Provider / commercial inquiry",
  "Something else",
] as const

export type ContactTopic = (typeof CONTACT_TOPICS)[number]
