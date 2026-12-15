/**
 * Made-up figures for the "See an example" preview of a busy project. They
 * live only in the browser, are never sent anywhere, and are always shown
 * under a "Sample data" label.
 */
export const SAMPLE_STATS = [
  { label: "Searches", value: "12,480", detail: "Last 30 days" },
  { label: "Fetches", value: "3,105", detail: "Last 30 days" },
  { label: "Provider cost", value: "$18.42", detail: "Last 30 days" },
] as const

export const SAMPLE_SAVINGS = { usd: "$6.10", callsAvoided: "2,214", speedup: "9.4" } as const

export interface SampleCall {
  when: string
  operation: "Search" | "Fetch"
  story: string
  latency: string
  outcome: "Success" | "Fell back"
}

export const SAMPLE_CALLS: readonly SampleCall[] = [
  { when: "2 min ago", operation: "Search", story: "Exa answered with 8 results", latency: "640 ms", outcome: "Success" },
  { when: "5 min ago", operation: "Search", story: "Answered from the cache, saving $0.005", latency: "38 ms", outcome: "Success" },
  { when: "11 min ago", operation: "Fetch", story: "Firecrawl read the page", latency: "1,210 ms", outcome: "Success" },
  { when: "14 min ago", operation: "Search", story: "Tavily was rate-limited, so Brave answered", latency: "910 ms", outcome: "Fell back" },
  { when: "20 min ago", operation: "Search", story: "Keenable answered for free with 6 results", latency: "520 ms", outcome: "Success" },
]
