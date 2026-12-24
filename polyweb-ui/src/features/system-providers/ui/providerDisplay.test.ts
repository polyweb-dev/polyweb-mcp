import { describe, expect, it } from "vitest"
import { capabilityList } from "./providerDisplay"

describe("capabilityList", () => {
  it("maps known capability codes to plain labels", () => {
    expect(capabilityList(["search", "fetch", "live_crawl"])).toBe("Search, Fetch, Live crawl")
  })

  it("falls back cleanly to sentence-case text for uncatalogued capability codes", () => {
    expect(capabilityList(["search", "social_transcripts", "ad-library"])).toBe(
      "Search, Social transcripts, Ad library",
    )
  })
})
