import type { Capability } from "@/domains/providers"

export const stripProtocol = (url: string) => {
  try { return new URL(url).host } catch { return url.replace(/^https?:\/\//, "").split("/")[0] ?? url }
}

/** Outcome of one connection test run from this page. */
export interface ProviderTestResult {
  success: boolean
  latencyMs: number
  message: string
}

/** A test outcome with the moment it finished (epoch ms). */
export interface TimedTestResult extends ProviderTestResult {
  checkedAt: number
}

const CAPABILITY_LABELS: Record<Capability, string> = {
  search: "Search",
  fetch: "Fetch",
  extract: "Extract",
  neural_search: "Neural search",
  live_crawl: "Live crawl",
  keyless_tier: "Keyless tier",
}

function fallbackCapabilityLabel(capability: string): string {
  const cleaned = capability.trim().replaceAll(/[_-]+/g, " ")
  return cleaned === "" ? "" : cleaned.charAt(0).toUpperCase() + cleaned.slice(1)
}

/** Plain-language capability list with a clean text fallback for uncatalogued values. */
export function capabilityList(capabilities: readonly (Capability | string)[]): string {
  return capabilities
    .map((capability) => CAPABILITY_LABELS[capability as Capability] ?? fallbackCapabilityLabel(capability))
    .filter((label) => label !== "")
    .join(", ")
}
