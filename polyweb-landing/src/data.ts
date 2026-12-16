import brave from "./assets/providers/brave.webp"
import exa from "./assets/providers/exa.webp"
import firecrawl from "./assets/providers/firecrawl.webp"
import keenable from "./assets/providers/keenable.webp"
import parallel from "./assets/providers/parallel.webp"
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
  { href: "#products", label: "Products" },
  { href: "#routing", label: "Routing" },
  { href: "#developers", label: "Developers" },
  { href: "#faq", label: "FAQ" },
]
